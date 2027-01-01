"""Lookup submission, result lifetime and field errors."""

from __future__ import annotations

import asyncio

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402

from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.ui import terms_view as terms_view_module  # noqa: E402
from wuwaterm_client.ui.terms_view import TermsView  # noqa: E402


class _Service:
    def __init__(self, responses=None) -> None:
        self.queries: list[str] = []
        self.responses = list(responses or ())

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("q", "")
        self.queries.append(query)
        if self.responses:
            nxt = self.responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return httpx.Response(200, json={"query": query, "matches": [], "request_id": f"req-{query}"})


def _client(handler, base_url: str | None = "https://test") -> ApiClient:
    return ApiClient(
        base_url,
        _test_transport=httpx.MockTransport(handler),
        token_provider=lambda: "wtd1.device.secret",
    )


def _card_action(card) -> QPushButton:
    buttons = card.findChildren(QPushButton)
    assert len(buttons) == 1, "the card must offer exactly one action here"
    return buttons[0]


def _request_id_labels(view: TermsView) -> list[QLabel]:
    return [
        lbl for lbl in view.findChildren(QLabel)
        if lbl.text() and (lbl.text().startswith("req-") or strings.REQUEST_ID_PLACEHOLDER in lbl.text() or "请求" in lbl.text())
    ]


async def _wait_idle(view: TermsView) -> None:
    for _ in range(100):
        await asyncio.sleep(0)
        if view.search_button.isEnabled() and not view.progress.is_running():
            return


def _submit_and_wait(view: TermsView, query: str | None = None) -> None:
    if query is not None:
        view.query_edit.setText(query)

    async def scenario() -> None:
        view.search_button.click()
        await _wait_idle(view)

    asyncio.run(scenario())


def test_a_client_with_no_address_asks_nothing(qapp) -> None:
    service = _Service()
    view = TermsView(_client(service, base_url=None))

    assert view.search_button.isEnabled() is False
    assert view.search_button.toolTip() == strings.TOOLTIP_NEEDS_ENDPOINT

    view.query_edit.setText("Jinhsi")
    view.query_edit.returnPressed.emit()

    assert service.queries == []
    assert view.empty_card.title_text == strings.EMPTY_TERMS_UNCONFIGURED_TITLE
    assert view.empty_card.title_text != strings.SETUP_STEPS_TITLE


def test_a_sentence_is_not_a_term_lookup(qapp) -> None:
    service = _Service()
    view = TermsView(_client(service))

    long_query = "今" * (terms_view_module.MAX_TERM_LENGTH + 1)
    view.query_edit.setText(long_query)
    view.search_button.click()

    assert service.queries == []
    assert view.table.model().rowCount() == 0
    assert view.empty_card.title_text == strings.TERMS_SENTENCE_HINT_TITLE
    assert view.empty_card.subtitle_text == strings.TERMS_SENTENCE_HINT_SUBTITLE

    carried: list[str] = []
    view.translate_requested.connect(carried.append)
    _card_action(view.empty_card).click()
    assert carried == [long_query]

    view.query_edit.setText("今汐\n")
    view.search_button.click()
    assert service.queries == []
    assert view.empty_card.title_text == strings.TERMS_SENTENCE_HINT_TITLE


def test_the_sentence_card_does_not_inherit_the_last_failure(qapp) -> None:
    service = _Service([
        httpx.Response(503, json={"error": {"code": "llm_unavailable", "message": "down"}, "request_id": "req-fail"}),
    ])
    view = TermsView(_client(service))

    _submit_and_wait(view, "今汐")
    assert view.banner.is_showing() is True

    view.query_edit.setText("今" * (terms_view_module.MAX_TERM_LENGTH + 1))
    view.search_button.click()

    assert view.empty_card.title_text == strings.TERMS_SENTENCE_HINT_TITLE
    assert view.banner.is_showing() is False
    assert view.field_error.is_showing() is False
    assert service.queries == ["今汐"]


def test_a_field_error_does_not_survive_into_the_sentence_card(qapp) -> None:
    service = _Service([
        httpx.Response(422, json={"error": {"code": "input_too_long", "message": "long"}, "request_id": "req-field"}),
    ])
    view = TermsView(_client(service))

    # First produce a field error on a short query, then also verify pressing Search
    # again on a newline query clears field_error without editing away first.
    _submit_and_wait(view, "今汐")
    assert view.field_error.is_showing() is True
    assert view.query_edit.property("invalid") is True

    # Editing clears stale field rejection and triggers no lookup.
    view.query_edit.setText("今汐\n")
    assert view.field_error.is_showing() is False
    assert view.query_edit.property("invalid") is not True
    assert service.queries == ["今汐"]

    # Now re-apply field_error directly via server rejection on a query, then test sentence click.
    service.responses.append(
        httpx.Response(422, json={"error": {"code": "input_too_long", "message": "long"}, "request_id": "req-field-2"})
    )
    _submit_and_wait(view, "漂泊者")
    assert view.field_error.is_showing() is True
    assert view.focusWidget() is view.query_edit
    view.query_edit.blockSignals(True)
    view.query_edit.setText("今汐\n")
    view.query_edit.blockSignals(False)
    assert view.field_error.is_showing() is True
    view.search_button.click()

    assert view.field_error.is_showing() is False
    assert view.empty_card.title_text == strings.TERMS_SENTENCE_HINT_TITLE


def test_request_id_visibility_across_idle_empty_and_missing_id_lookups(qapp) -> None:
    service = _Service([
        httpx.Response(200, json={"query": "无此词", "matches": [], "request_id": "req-empty"}),
        httpx.ConnectError("offline"),
    ])
    view = TermsView(_client(service))

    # Before any lookup: diagnostics button is hidden.
    assert view.diagnostics_button.isVisibleTo(view) is False

    # Empty result still exposes diagnostics with the request_id.
    _submit_and_wait(view, "无此词")
    assert view.diagnostics_button.isVisibleTo(view) is True
    view.diagnostics_button.click()
    assert any(lbl.isVisibleTo(view) and "req-empty" in lbl.text() for lbl in _request_id_labels(view))

    # Network failure with no request_id shows the placeholder.
    _submit_and_wait(view, "离线")
    assert view.diagnostics_button.isVisibleTo(view) is True
    assert any(lbl.isVisibleTo(view) and strings.REQUEST_ID_PLACEHOLDER in lbl.text() for lbl in _request_id_labels(view))

    # Endpoint reset returns to idle: diagnostics hidden.
    view.reset_for_endpoint_change()
    assert view.diagnostics_button.isVisibleTo(view) is False


def test_completed_lookup_reenables_search_and_failure_clears_previous_matches(qapp) -> None:
    service = _Service([
        httpx.Response(200, json={
            "query": "今汐",
            "matches": [{"zh": "今汐", "en": "Jinhsi", "category": "resonator", "score": 100.0, "reason": "exact"}],
            "request_id": "req-ok",
        }),
        httpx.ConnectError("offline"),
    ])
    view = TermsView(_client(service))

    async def scenario() -> None:
        view.query_edit.setText("今汐")
        view.search_button.click()
        assert not view.search_button.isEnabled()
        view.search_button.click()
        await _wait_idle(view)

    asyncio.run(scenario())
    assert service.queries == ["今汐"]
    assert view.search_button.isEnabled() is True
    assert view.table.model().rowCount() == 1

    _submit_and_wait(view, "今汐")
    assert view.table.model().rowCount() == 0
    assert view.search_button.isEnabled() is True
