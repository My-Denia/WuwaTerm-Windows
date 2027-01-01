"""Tests for wuwaterm_client.api against a mocked httpx transport.

No network access, no running server, no Qt event loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json

import document_stream as ds
import httpx
import pytest

from wuwaterm_client import credentials, errors, strings
from wuwaterm_client.api import (
    CAPABILITY_TARGETED_REPAIR,
    CAPABILITY_TARGETED_REVIEW,
    ApiClient,
    MetaResult,
    QuickDraft,
    TargetedRepairEdit,
    TargetedRepairPreviewResult,
    TargetedRepairSpan,
    TargetedReviewResult,
    TargetedReviewSegment,
    TargetedReviewTarget,
)
from wuwaterm_client.errors import ERROR_TIMEOUT, ERROR_UNKNOWN, ClientError
from wuwaterm_client.services.streaming import DocumentText


def _client(handler, *, caps: tuple[str, ...] | None = None, **kwargs) -> ApiClient:
    if caps is not None:
        inner = handler

        async def wrapped(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/v1/capabilities"):
                return httpx.Response(
                    200,
                    json={"api_version": "v1", "capabilities": list(caps), "request_id": "req-caps"},
                )
            res = inner(request)
            return await res if asyncio.iscoroutine(res) else res

        transport = httpx.MockTransport(wrapped)
    else:
        transport = httpx.MockTransport(handler)
    token_provider = kwargs.pop("token_provider", lambda: "wtd1.deadbeef.secret")
    base_url = kwargs.pop("base_url", "https://test")
    return ApiClient(base_url, token_provider=token_provider, _test_transport=transport, **kwargs)


def _run(client: ApiClient, action):
    async def scenario():
        try:
            return await action(client)
        finally:
            await client.aclose()

    return asyncio.run(scenario())


def _run_error(client: ApiClient, action) -> ClientError:
    async def scenario() -> ClientError:
        try:
            with pytest.raises(ClientError) as caught:
                await action(client)
            return caught.value
        finally:
            await client.aclose()

    return asyncio.run(scenario())


def _translation_payload(**overrides) -> dict:
    return {
        "kind": "exact",
        "text": "Rover",
        "direction": "en",
        "dictionary_miss": False,
        "request_id": "req-1",
        **overrides,
    }


def _meta_payload(**overrides) -> dict:
    return {
        "service_version": "0.32.0",
        "api_version": "v1",
        "schema_version": "1",
        "source_profile": "official",
        "source_commit": "abc123",
        "term_count": 42,
        "llm_configured": True,
        "request_id": "req-meta",
        **overrides,
    }


def test_bearer_header_and_direction_parameters_sent_exactly() -> None:
    seen: list[tuple[str | None, dict]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers.get("authorization"), json.loads(request.content)))
        return ds.answer(request, **_translation_payload())

    client = _client(handler, caps=("document-translation-v1",), token_provider=lambda: "wtd1.abc123.supersecret")

    async def run(c: ApiClient) -> None:
        await c.translate("test text", to="en")
        await c.translate("test text", to=None)

    _run(client, run)
    assert seen[0][0] == "Bearer wtd1.abc123.supersecret"
    assert seen[0][1]["to"] == "en"
    assert "to" not in seen[1][1] and seen[1][1]["source"] == "test text"


@pytest.mark.parametrize("target", [
    "https://other.example.com/stolen",
    "https://test/redirected",
])
def test_redirects_are_not_followed_with_the_device_token(target: str) -> None:
    seen: list[tuple[str, str | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(307, headers={"location": target})

    err = _run_error(
        _client(handler, token_provider=lambda: "wtd1.example.secret"),
        lambda c: c.get_meta(),
    )
    assert err.code == ERROR_UNKNOWN
    assert seen == [("https://test/v1/meta", "Bearer wtd1.example.secret")]


SERVER_ERROR_CODES = [
    (errors.ERROR_UNAUTHORIZED, 401, strings.ERROR_MSG_UNAUTHORIZED),
    (errors.ERROR_FORBIDDEN, 403, strings.ERROR_MSG_FORBIDDEN),
    (errors.ERROR_RATE_LIMITED, 429, strings.ERROR_MSG_RATE_LIMITED),
    (errors.ERROR_PAYLOAD_TOO_LARGE, 413, strings.ERROR_MSG_PAYLOAD_TOO_LARGE),
    (errors.ERROR_INVALID_REQUEST, 400, strings.ERROR_MSG_INVALID_REQUEST),
    (errors.ERROR_INPUT_TOO_LONG, 422, strings.ERROR_MSG_INPUT_TOO_LONG),
    (errors.ERROR_LLM_UNAVAILABLE, 503, strings.ERROR_MSG_LLM_UNAVAILABLE),
    (errors.ERROR_LLM_BUDGET_EXHAUSTED, 503, strings.ERROR_MSG_LLM_BUDGET_EXHAUSTED),
    (errors.ERROR_INTERNAL, 500, strings.ERROR_MSG_INTERNAL),
    ("a_future_code_this_client_does_not_know", 418, strings.ERROR_MSG_UNKNOWN),
]


@pytest.mark.parametrize("code,status,expected_message", SERVER_ERROR_CODES)
def test_each_stable_and_unknown_error_code_renders_mapped_message(
    code: str, status: int, expected_message: str
) -> None:
    client = _client(
        lambda _req: httpx.Response(
            status,
            json={"error": {"code": code, "message": "server-side text, not used"}, "request_id": "req-err"},
        ),
        caps=("document-translation-v1",),
    )
    exc = _run_error(client, lambda c: c.translate("test text"))
    assert (exc.code, exc.message, exc.request_id, exc.status_code) == (code, expected_message, "req-err", status)


LLM_FAILURE_DETAIL_CASES = [
    (errors.ERROR_LLM_UNAVAILABLE, "not_configured", "not_configured", strings.ERROR_MSG_LLM_DETAIL_NOT_CONFIGURED),
    (errors.ERROR_LLM_UNAVAILABLE, "auth_failed", "auth_failed", strings.ERROR_MSG_LLM_DETAIL_AUTH_FAILED),
    (errors.ERROR_LLM_UNAVAILABLE, "insufficient_balance", "insufficient_balance", strings.ERROR_MSG_LLM_DETAIL_INSUFFICIENT_BALANCE),
    (errors.ERROR_LLM_UNAVAILABLE, "model_not_found", "model_not_found", strings.ERROR_MSG_LLM_DETAIL_MODEL_NOT_FOUND),
    (errors.ERROR_LLM_UNAVAILABLE, "invalid_parameters", "invalid_parameters", strings.ERROR_MSG_LLM_DETAIL_INVALID_PARAMETERS),
    (errors.ERROR_LLM_UNAVAILABLE, "timeout", "timeout", strings.ERROR_MSG_LLM_DETAIL_TIMEOUT),
    (errors.ERROR_LLM_UNAVAILABLE, "truncated_output", "truncated_output", strings.ERROR_MSG_LLM_DETAIL_TRUNCATED_OUTPUT),
    (errors.ERROR_LLM_UNAVAILABLE, "upstream_error", "upstream_error", strings.ERROR_MSG_LLM_DETAIL_UPSTREAM_ERROR),
    (errors.ERROR_LLM_UNAVAILABLE, "invalid_response", "invalid_response", strings.ERROR_MSG_LLM_DETAIL_INVALID_RESPONSE),
    (errors.ERROR_LLM_UNAVAILABLE, "connection_failed", "connection_failed", strings.ERROR_MSG_LLM_DETAIL_CONNECTION_FAILED),
    (errors.ERROR_LLM_UNAVAILABLE, ..., None, strings.ERROR_MSG_LLM_UNAVAILABLE),
    (errors.ERROR_LLM_UNAVAILABLE, None, None, strings.ERROR_MSG_LLM_UNAVAILABLE),
    (errors.ERROR_LLM_UNAVAILABLE, "future_unmapped_reason", None, strings.ERROR_MSG_LLM_UNAVAILABLE),
    (errors.ERROR_INTERNAL, "auth_failed", None, strings.ERROR_MSG_INTERNAL),
]


@pytest.mark.parametrize("code,raw_detail,expected_detail,expected_message", LLM_FAILURE_DETAIL_CASES)
def test_llm_unavailable_detail_maps_across_sync_stream_and_review(
    code: str,
    raw_detail: object,
    expected_detail: str | None,
    expected_message: str,
) -> None:
    raw_server_text = "raw-upstream-secret-do-not-expose"
    detail_field = {} if raw_detail is ... else {"detail": raw_detail}

    def check(exc: ClientError, req_id: str) -> None:
        assert (exc.code, exc.detail, exc.message, exc.request_id) == (code, expected_detail, expected_message, req_id)
        status = errors.error_status(exc)
        assert status.startswith(expected_message) and req_id in status
        assert raw_server_text not in exc.message and raw_server_text not in status
        assert "future_unmapped_reason" not in exc.message and "future_unmapped_reason" not in status

    sync_client = _client(
        lambda _req: httpx.Response(
            503, json={"error": {"code": code, "message": raw_server_text, **detail_field}, "request_id": "req-sync"}
        ),
        caps=("document-translation-v1",),
    )
    check(_run_error(sync_client, lambda c: c.translate("甲")), "req-sync")

    def stream_handler(_req: httpx.Request) -> httpx.Response:
        unit1 = dict(start=0, end=3, core_start=0, core_end=1)
        stream = (
            ds.begin(2, direction="en", request_id="req-stream")
            + ds.frame("unit", **unit1)
            + ds.frame("segment", **unit1, text="A", kind="llm", dictionary_miss=False)
            + ds.frame(
                "error",
                request_id="req-stream",
                code=code,
                message=raw_server_text,
                retryable=True,
                usage={"model_calls": 1},
                **detail_field,
            )
        )
        return httpx.Response(200, content=stream)

    draft = QuickDraft()
    stream_client = _client(stream_handler, caps=("document-translation-v1",))
    check(_run_error(stream_client, lambda c: c.translate("甲\n\n乙", draft=draft)), "req-stream")
    assert draft.text() == "A\n\n"

    review_client = _client(
        lambda _req: httpx.Response(
            503, json={"error": {"code": code, "message": raw_server_text, **detail_field}, "request_id": "req-rev"}
        )
    )
    check(_run_error(review_client, lambda c: c.semantic_review("甲", "A", "en")), "req-rev")


def test_cancel_connect_error_and_timeout_render_transport_messages() -> None:
    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return ds.answer(request, **_translation_payload())

    async def cancel_scenario(c: ApiClient) -> ClientError:
        task = asyncio.ensure_future(c.translate("test text"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(ClientError) as caught:
            await task
        return caught.value

    cancelled = _run(_client(slow_handler, caps=("document-translation-v1",)), cancel_scenario)
    assert (cancelled.code, cancelled.message, cancelled.request_id) == (
        errors.ERROR_CANCELLED,
        strings.STATUS_CANCELLED,
        None,
    )

    for exc_type, expected_code, expected_msg in [
        (httpx.ConnectError, errors.ERROR_OFFLINE, strings.ERROR_MSG_OFFLINE),
        (httpx.ReadTimeout, errors.ERROR_TIMEOUT, strings.ERROR_MSG_TIMEOUT),
    ]:
        def fail(request: httpx.Request, err_cls=exc_type) -> httpx.Response:
            raise err_cls("boom", request=request)

        err = _run_error(_client(fail, caps=("document-translation-v1",)), lambda c: c.translate("test text"))
        assert (err.code, err.message) == (expected_code, expected_msg)


def test_lookup_terms_and_get_meta_round_trip() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/terms":
            assert request.url.params["q"] == "test query"
            return httpx.Response(
                200,
                json={
                    "query": "test query",
                    "matches": [{"zh": "test-zh", "en": "Rover", "category": "character", "score": 1.0, "reason": "exact"}],
                    "request_id": "req-terms",
                },
            )
        return httpx.Response(
            200,
            json=_meta_payload(
                source_game_version="3.7.0",
                source_resource_version="3.7.8",
                source_changelist="8975829",
                future_field="not-read",
            ),
        )

    async def run(c: ApiClient):
        return await c.lookup_terms("test query"), await c.get_meta()

    terms, meta = _run(_client(handler), run)
    assert (terms.query, terms.matches[0].en, terms.request_id) == ("test query", "Rover", "req-terms")
    assert (meta.service_version, meta.schema_version, meta.source_profile, meta.source_commit) == (
        "0.32.0", "1", "official", "abc123",
    )
    assert (meta.source_game_version, meta.term_count, meta.llm_configured, meta.request_id) == (
        "3.7.0", 42, True, "req-meta",
    )
    for ignored in ("source_resource_version", "source_changelist", "future_field"):
        assert ignored not in meta.__dataclass_fields__


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("3.7.0", "3.7.0"),
        ("  3.7.0  ", "3.7.0"),
        (None, None),
        ("", None),
        ("   ", None),
        ("unavailable", None),
        ("Unavailable", None),
        ("3.7.0\x00", None),
        ("3.7.\ud800", None),
        ("g" * 129, None),
    ],
)
def test_meta_result_parses_and_normalizes_source_game_version(raw_value, expected) -> None:
    payload = _meta_payload(service_version="0.4.0", source_game_version=raw_value, request_id="req-meta-gv")
    assert MetaResult.from_json(payload).source_game_version == expected


def test_meta_result_defaults_missing_source_game_version_to_none_and_rejects_non_string() -> None:
    base = _meta_payload(service_version="0.4.0", request_id="req-meta-gv")
    assert MetaResult.from_json(base).source_game_version is None
    err = _run_error(_client(lambda _req: httpx.Response(200, json={**base, "source_game_version": 370})), lambda c: c.get_meta())
    assert err.code == ERROR_UNKNOWN


def test_credential_failures_are_refused_before_transport() -> None:
    from wuwaterm_client.credentials import CredentialStoreUnavailable

    called = False

    async def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    def unavailable():
        raise CredentialStoreUnavailable("vault unavailable")

    for provider in (lambda: None, lambda: "wtd1.device.sécret", unavailable):
        err = _run_error(_client(handler, token_provider=provider), lambda c: c.get_meta())
        assert err.code == errors.ERROR_UNAUTHORIZED
    assert not called


def test_a_server_side_deadline_is_reported_as_a_timeout() -> None:
    err = _run_error(
        _client(
            lambda _req: httpx.Response(
                504, json={"error": {"code": "internal", "message": "timed out"}, "request_id": "req-504"}
            )
        ),
        lambda c: c.get_meta(),
    )
    assert (err.code, err.request_id) == (ERROR_TIMEOUT, "req-504")


@pytest.mark.parametrize(
    ("route", "make_response"),
    [
        ("meta", lambda: httpx.Response(200, text="<html>hello from something else</html>")),
        ("terms", lambda: httpx.Response(200, json={"unexpected": True})),
        ("terms", lambda: httpx.Response(200, json={"query": "x", "matches": "not-a-list", "request_id": "r"})),
        ("meta", lambda: httpx.Response(200, json={k: v for k, v in _meta_payload().items() if k != "source_profile"})),
        ("meta", lambda: httpx.Response(200, headers={"content-encoding": "gzip"}, content=b"this is not gzip at all")),
    ],
    ids=["html-body", "missing-terms-fields", "non-list-matches", "missing-source-profile", "bad-gzip"],
)
def test_malformed_or_unexpected_responses_become_unknown_client_error(route: str, make_response) -> None:
    client = _client(lambda _req: make_response())
    action = (lambda c: c.get_meta()) if route == "meta" else (lambda c: c.lookup_terms("x"))
    assert _run_error(client, action).code == ERROR_UNKNOWN


def test_wrong_type_in_translation_result_becomes_unknown_client_error() -> None:
    client = _client(lambda req: ds.answer(req, **_translation_payload(text=[])), caps=("document-translation-v1",))
    assert _run_error(client, lambda c: c.translate("x")).code == ERROR_UNKNOWN


def test_the_client_does_not_trust_environment_proxies(monkeypatch) -> None:
    captured: list[dict] = []
    real_async_client = httpx.AsyncClient

    def spy_client(*args, **kwargs):
        captured.append(dict(kwargs))
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", spy_client)
    client = ApiClient("http://127.0.0.1:8787")
    try:
        assert captured and captured[-1].get("trust_env") is False
    finally:
        asyncio.run(client.aclose())


def test_request_guard_refuses_off_origin_and_credentialed_targets_before_token() -> None:
    seen = {"called": False}
    tokens = {"reads": 0}

    async def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        seen["called"] = True
        return ds.answer(request, **_translation_payload())

    def token_provider() -> str:
        tokens["reads"] += 1
        return "wtd1.abc123.supersecret"

    targets = (
        "http://198.51.100.7:9/steal",
        "https://attacker:pw@test/v1/terms",
        "https://user@test/v1/terms",
        "https://test/v1/terms?q=x",
        "https://test/v1/terms#frag",
        "http://test/v1/terms",
        "https://test:8443/v1/terms",
    )

    async def run(c: ApiClient) -> list[str]:
        codes = []
        for target in targets:
            with pytest.raises(ClientError) as caught:
                await c._request("GET", target)
            codes.append(caught.value.code)
        return codes

    codes = _run(_client(handler, token_provider=token_provider), run)
    assert codes == [errors.ERROR_INSECURE_ENDPOINT] * len(targets)
    assert seen["called"] is False and tokens["reads"] == 0


def test_a_base_address_with_a_path_prefix_keeps_it_on_every_route() -> None:
    sent: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/capabilities"):
            return httpx.Response(
                200,
                json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "c"},
            )
        sent.append(str(request.url))
        if request.url.path.endswith("/v1/documents/translations"):
            return ds.answer(request, **_translation_payload())
        if request.url.path.endswith("/v1/terms"):
            return httpx.Response(200, json={"query": "x", "matches": [], "request_id": "r"})
        return httpx.Response(200, json=_meta_payload(schema_version=None, source_profile=None, source_commit=None, term_count=0, llm_configured=False, request_id="r"))

    for base in ("https://site.example/wuwaterm-api", "https://site.example/wuwaterm-api/"):
        client = _client(handler, base_url=base, token_provider=lambda: "wtd1.abc123.supersecret")

        async def run(c: ApiClient) -> None:
            await c.translate("test text")
            await c.lookup_terms("x")
            await c.get_meta()

        _run(client, run)

    assert sent == [
        "https://site.example/wuwaterm-api/v1/documents/translations",
        "https://site.example/wuwaterm-api/v1/terms?q=x",
        "https://site.example/wuwaterm-api/v1/meta",
    ] * 2


def test_default_token_provider_isolates_credentials_by_origin(monkeypatch) -> None:
    vault: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(credentials.keyring, "set_password", lambda s, u, p: vault.__setitem__((s, u), p))
    monkeypatch.setattr(credentials.keyring, "get_password", lambda s, u: vault.get((s, u)))
    monkeypatch.setattr(credentials.keyring, "delete_password", lambda s, u: vault.pop((s, u), None))

    credentials.store_token("wtd1.legacy.should-not-leak")
    credentials.store_token("wtd1.serverA.token", origin="https://a.example")
    credentials.store_token("wtd1.serverB.token", origin="https://b.example:8443")

    seen_auth: list[tuple[str, str | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v1/capabilities"):
            return httpx.Response(
                200,
                json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "c"},
            )
        seen_auth.append((str(request.url), request.headers.get("authorization")))
        return ds.answer(request, **_translation_payload())

    client = ApiClient("https://a.example/wuwaterm-api", _test_transport=httpx.MockTransport(handler))

    async def run(c: ApiClient) -> str:
        await c.translate("test text")
        c.update_base_url("https://c.example/wuwaterm-api")
        with pytest.raises(ClientError) as missing:
            await c.translate("test text")
        c.update_base_url("https://b.example:8443/v1root")
        await c.translate("test text")
        return missing.value.code

    assert _run(client, run) == errors.ERROR_UNAUTHORIZED
    assert seen_auth == [
        ("https://a.example/wuwaterm-api/v1/documents/translations", "Bearer wtd1.serverA.token"),
        ("https://b.example:8443/v1root/v1/documents/translations", "Bearer wtd1.serverB.token"),
    ]


def test_review_targets_encodes_decodes_and_downgrades_without_capability() -> None:
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "request_id": "req-targets-1",
                "targets_version": "targeted-review-v1",
                "reasons": ["structure", "numeric_attribution", "negation_polarity", "term_ambiguity", "extreme_length_ratio"],
                "segments_checked": 2,
                "targets": [{"index": 1, "segment_id": "s1", "priority": 1, "reasons": ["structure", "numeric_attribution"]}],
            },
        )

    segments = [
        TargetedReviewSegment(source="普通文本。", target="Plain text.", segment_id="s0"),
        TargetedReviewSegment(source="攻击提升 20%，生命提升 10%。", target="ATK +10%, HP +20%.", segment_id="s1"),
    ]

    async def run(c: ApiClient):
        assert await c.review_targets("en", segments, capabilities=frozenset()) is None
        assert seen == []
        return await c.review_targets("en", segments, capabilities=frozenset({CAPABILITY_TARGETED_REVIEW}))

    result = _run(_client(handler), run)
    assert isinstance(result, TargetedReviewResult)
    assert (result.request_id, result.segments_checked) == ("req-targets-1", 2)
    assert result.targets == (TargetedReviewTarget(index=1, segment_id="s1", priority=1, reasons=("structure", "numeric_attribution")),)
    assert len(seen) == 1
    assert (seen[0].method, str(seen[0].url)) == ("POST", "https://test/v1/reviews/targets")
    assert seen[0].headers["authorization"] == "Bearer wtd1.deadbeef.secret"
    assert json.loads(seen[0].content) == {
        "targets_version": "targeted-review-v1",
        "direction": "en",
        "segments": [
            {"source": "普通文本。", "target": "Plain text.", "segment_id": "s0"},
            {"source": "攻击提升 20%，生命提升 10%。", "target": "ATK +10%, HP +20%.", "segment_id": "s1"},
        ],
    }


def test_review_repair_preview_decodes_safety_fields_and_rejects_mismatched_revisions() -> None:
    source, target, repaired = "价格是 100 元。", "The price is 10 yuan.", "The price is 100 yuan."
    span_start = target.index("10")
    edit = TargetedRepairEdit(
        target_span=TargetedRepairSpan(start=span_start, end=span_start + 2, text="10"),
        replacement="100",
    )
    good_payload = {
        "request_id": "req-repair-1",
        "repair_version": "targeted-repair-v1",
        "segment_id": "s0",
        "repaired_target": repaired,
        "target_revision_before": hashlib.sha256(target.encode("utf-8")).hexdigest(),
        "target_revision_after": hashlib.sha256(repaired.encode("utf-8")).hexdigest(),
        "term_effect": "none",
        "structure_delta": {"resolved_rules": ["number_missing", "number_unexpected"], "introduced_rules": []},
        "attribution_cleared": False,
        "safe_to_apply": True,
    }
    responses = [
        httpx.Response(200, json=good_payload),
        httpx.Response(200, json={**good_payload, "target_revision_after": "0" * 64}),
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, str(request.url)) == ("POST", "https://test/v1/reviews/repair-preview")
        assert request.headers["authorization"] == "Bearer wtd1.deadbeef.secret"
        return responses.pop(0)

    async def run(c: ApiClient):
        ok = await c.review_repair_preview(
            source, target, "en", edit, segment_id="s0", capabilities=frozenset({CAPABILITY_TARGETED_REPAIR})
        )
        with pytest.raises(ClientError) as bad:
            await c.review_repair_preview(
                source, target, "en", edit, segment_id="s0", capabilities=frozenset({CAPABILITY_TARGETED_REPAIR})
            )
        return ok, bad.value

    preview, bad_error = _run(_client(handler), run)
    assert isinstance(preview, TargetedRepairPreviewResult)
    assert (preview.safe_to_apply, preview.term_effect, preview.new_layer1_issues, preview.resolved_layer1_issues, preview.repaired_target) == (
        True, "none", (), ("number_missing", "number_unexpected"), repaired,
    )
    assert bad_error.code == ERROR_UNKNOWN


def test_targeted_endpoints_preserve_error_envelopes_and_downgrade_on_legacy_404() -> None:
    responses = [
        httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}, "request_id": "r-404"}),
        httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}, "request_id": "r-404b"}),
        httpx.Response(429, json={"error": {"code": "rate_limited", "message": "slow down"}, "request_id": "r-429"}),
        httpx.Response(422, json={"error": {"code": "input_too_long", "message": "too long"}, "request_id": "r-422"}),
    ]
    seg = [TargetedReviewSegment(source="原文", target="Target", segment_id="s0")]
    edit = TargetedRepairEdit(target_span=TargetedRepairSpan(start=0, end=6, text="Target"), replacement="Fixed")

    async def run(c: ApiClient):
        assert await c.review_targets("en", seg) is None
        assert await c.review_repair_preview("原文", "Target", "en", edit) is None
        with pytest.raises(ClientError) as err_targets:
            await c.review_targets("en", seg)
        with pytest.raises(ClientError) as err_preview:
            await c.review_repair_preview("原文", "Target", "en", edit)
        return err_targets.value, err_preview.value

    err_t, err_p = _run(_client(lambda _req: responses.pop(0)), run)
    assert (err_t.code, err_t.request_id, err_t.status_code) == ("rate_limited", "r-429", 429)
    assert (err_p.code, err_p.request_id, err_p.status_code) == ("input_too_long", "r-422", 422)


def test_official_collisions_map_target_direction_to_source_and_project_hits() -> None:
    revision = "a" * 64
    requests: list[dict] = []
    wrong_side = {"value": False}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1",
                "capabilities": ["dictionary-identity-v1", "official-term-collisions-v1"],
                "request_id": "req-caps",
            })
        if request.url.path == "/v1/dictionary":
            return httpx.Response(200, json={
                "revision": revision, "schema_version": "3", "source_commit": None,
                "source_game_version": None, "term_count": 2, "request_id": "req-id",
            })
        assert request.url.path == "/v1/terms/official-collisions"
        body = json.loads(request.content)
        requests.append(body)
        source_lang = "en" if body["direction"] == "en_to_zh" else "zh"
        if wrong_side["value"]:
            source_lang = "zh" if source_lang == "en" else "en"
        return httpx.Response(200, json={
            "direction": body["direction"],
            "matches": [{"source": s, "zh": f"中:{s}", "en": f"EN:{s}", "direction": source_lang} for s in body["sources"]],
            "request_id": "req-collisions",
        })

    async def run(c: ApiClient):
        await c.get_capabilities()
        returned, hits = await c.lookup_official_collisions([
            ("Forte Circuit", "zh"), ("秧秧", "en"), ("Forte Circuit", "zh"), ("   ", "zh"), ("ignored", "ja"),
        ])
        assert c.official_collision_source().uses_dictionary
        wrong_side["value"] = True
        with pytest.raises(ClientError) as refusal:
            await c.lookup_official_collisions([("秧秧", "en")])
        return returned, hits, refusal.value

    returned, hits, refusal = _run(_client(handler), run)
    assert requests[:2] == [
        {"direction": "zh_to_en", "sources": ["秧秧"]},
        {"direction": "en_to_zh", "sources": ["Forte Circuit"]},
    ]
    assert returned == revision
    assert hits == {
        ("秧秧", "en"): {"zh": "中:秧秧", "en": "EN:秧秧", "source": "秧秧", "direction": "en"},
        ("Forte Circuit", "zh"): {"zh": "中:Forte Circuit", "en": "EN:Forte Circuit", "source": "Forte Circuit", "direction": "zh"},
    }
    assert refusal.code == ERROR_UNKNOWN


def test_document_continuation_preserves_direction_structure_and_checked_text() -> None:
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/documents/translations"
        body = json.loads(request.content)
        sent.append(body)
        assert "name" not in request.content.decode()
        assert body["source"] == "甲乙" and body["structures"] == [{"at": 1, "hint": ""}]
        start = len(sent) - 1
        unit = dict(start=start, end=start + 1, core_start=start, core_end=start + 1)
        stream = ds.begin(2 - start) + b": keepalive\n\n" + ds.frame("unit", **unit)
        parts = (
            [dict(index=0, lo=0, hi=1, text="A")]
            if not start
            else [dict(index=0, lo=1, hi=1, text=""), dict(index=1, lo=0, hi=1, text="B")]
        )
        stream += ds.frame("segment", **unit, text="AB"[start], parts=parts, kind="llm", dictionary_miss=False)
        stream += ds.complete(1) if start else ds.frame("complete", status="partial", reason="unit_limit", usage={"model_calls": 1})
        return httpx.Response(200, content=stream)

    result = _run(_client(handler, caps=("document-translation-v1",)), lambda c: c.translate("甲{name}乙"))
    assert result.text == "A{name}B"
    assert "to" not in sent[0] and sent[1]["to"] == "en"
    assert sent[1]["done"] == [dict(start=0, end=1, origin="machine", target="A", refs=[])]


def test_a_closing_tag_at_a_unit_boundary_goes_with_what_it_closes() -> None:
    doc = DocumentText("<b>甲</b><i>乙</i>")

    def said(start: int, part: int, text: str) -> str:
        return doc.restore(dict(start=start, end=start + 1, core_start=start, core_end=start + 1,
                                text=text, parts=[dict(index=part, text=text)]))

    assert doc.original(1) == len("<b>甲</b>")
    assert [said(0, 1, "A"), said(1, 3, "B")] == ["<b>A</b>", "<i>B</i>"]


@pytest.mark.parametrize("ending,code", [
    (b"", "offline"),
    (ds.frame("complete", status="partial", reason="call_limit", usage={"model_calls": 0}), "document_no_progress"),
])
def test_interrupted_or_stalled_document_never_replays_on_its_own(ending, code) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=ds.begin(1) + ending)

    err = _run_error(_client(handler, caps=("document-translation-v1",)), lambda c: c.translate("甲"))
    assert err.code == code
    assert calls == ["/v1/documents/translations"]


def test_old_core_still_answers_lookups_without_receiving_the_manuscript() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json=dict(request_id="r", api_version="v1", capabilities=[]))
        assert request.url.path == "/v1/terms"
        return httpx.Response(200, json=dict(request_id="r", query="甲", matches=[]))

    async def run(c: ApiClient) -> None:
        with pytest.raises(ClientError, match="更新 Core"):
            await c.translate("甲")
        assert not (await c.lookup_terms("甲")).matches

    _run(_client(handler), run)
