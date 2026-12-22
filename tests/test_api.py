"""Tests for wuwaterm_client.api against a mocked httpx transport.

No network access, no running server, no Qt event loop.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from wuwaterm_client import errors, strings
from wuwaterm_client.api import ApiClient, MetaResult
from wuwaterm_client.errors import ERROR_TIMEOUT, ERROR_UNKNOWN, ClientError


def _client(handler, **kwargs) -> ApiClient:
    transport = httpx.MockTransport(handler)
    token_provider = kwargs.pop("token_provider", lambda: "wtd1.deadbeef.secret")
    return ApiClient(
        "https://test",
        token_provider=token_provider,
        _test_transport=transport,
        **kwargs,
    )


def _translation_payload(**overrides) -> dict:
    payload = {
        "kind": "exact",
        "text": "Rover",
        "direction": "en",
        "dictionary_miss": False,
        "request_id": "req-1",
    }
    payload.update(overrides)
    return payload


def test_bearer_header_sent_exactly() -> None:
    captured: dict[str, str | None] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json=_translation_payload())

    client = _client(handler, token_provider=lambda: "wtd1.abc123.supersecret")

    async def scenario() -> None:
        await client.translate("test text")
        await client.aclose()

    asyncio.run(scenario())
    assert captured["authorization"] == "Bearer wtd1.abc123.supersecret"


@pytest.mark.parametrize("target", [
    "https://other.example.com/stolen",
    "https://test/redirected",
])
def test_redirects_are_not_followed_with_the_device_token(target: str) -> None:
    seen: list[tuple[str, str | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(307, headers={"location": target})

    client = _client(handler, token_provider=lambda: "wtd1.example.secret")

    async def scenario() -> None:
        try:
            response = await client._request("GET", "/v1/meta")
            assert response.status_code == 307
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert seen == [("https://test/v1/meta", "Bearer wtd1.example.secret")]


_LONG_DOC_ANCHOR = {
    "topic": "今州",
    "section_path": ["卷一", "第一章"],
    "active_entities": [],
    "established_renderings": [
        {"source": f"角色{index}", "target": f"Hero{index}", "authority": "auto"}
        for index in range(8)
    ]
    + [{"source": "岁主", "target": "Sentinel", "authority": "human"}],
    "entity_profiles": [{"name": "今汐", "rendering": "Jinhsi", "pronoun": "she"}],
}


def test_document_anchor_is_degraded_for_a_pre_ledger_backend() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_translation_payload())

    client = _client(handler)
    client._capabilities = frozenset({"translation-context-v1", "user-memory-context-v1"})

    async def scenario() -> None:
        await client.translate("test text", context={"document_anchor": dict(_LONG_DOC_ANCHOR)})
        await client.aclose()

    asyncio.run(scenario())
    sent = captured["body"]["context"]["document_anchor"]  # type: ignore[index]
    assert sent["section_heading"] == "第一章"
    assert "section_path" not in sent and "entity_profiles" not in sent
    assert len(sent["established_renderings"]) == 6
    assert all("authority" not in pair for pair in sent["established_renderings"])
    assert sent["established_renderings"][0] == {"source": "岁主", "target": "Sentinel"}


def test_document_anchor_keeps_the_ledger_fields_for_a_capable_backend() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_translation_payload())

    client = _client(handler)
    client._capabilities = frozenset(
        {"translation-context-v1", "user-memory-context-v1", "long-doc-ledger-v1"}
    )

    async def scenario() -> None:
        await client.translate("test text", context={"document_anchor": dict(_LONG_DOC_ANCHOR)})
        await client.aclose()

    asyncio.run(scenario())
    sent = captured["body"]["context"]["document_anchor"]  # type: ignore[index]
    assert sent["section_path"] == ["卷一", "第一章"]
    assert "section_heading" not in sent
    assert [
        pair["authority"] for pair in sent["established_renderings"] if pair["source"] == "岁主"
    ] == ["human"]
    assert sent["entity_profiles"][0]["pronoun"] == "she"


def test_to_param_sent_for_forced_direction() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_translation_payload())

    client = _client(handler)

    async def scenario() -> None:
        await client.translate("test text", to="en")
        await client.aclose()

    asyncio.run(scenario())
    assert captured["body"] == {"text": "test text", "to": "en"}


def test_to_param_omitted_for_auto_direction() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_translation_payload())

    client = _client(handler)

    async def scenario() -> None:
        await client.translate("test text", to=None)
        await client.aclose()

    asyncio.run(scenario())
    assert "to" not in captured["body"]
    assert captured["body"] == {"text": "test text"}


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
]


@pytest.mark.parametrize("code,status,expected_message", SERVER_ERROR_CODES)
def test_each_stable_error_code_renders_mapped_message(
    code: str, status: int, expected_message: str
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            json={
                "error": {"code": code, "message": "server-side text, not used"},
                "request_id": "req-err",
            },
        )

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.translate("test text")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected ClientError")

    exc = asyncio.run(scenario())
    assert exc.code == code
    assert exc.message == expected_message
    assert exc.request_id == "req-err"
    assert exc.status_code == status


def test_unrecognized_error_code_falls_back_to_unknown_message() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            418,
            json={
                "error": {"code": "a_future_code_this_client_does_not_know", "message": "x"},
                "request_id": "req-future",
            },
        )

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.translate("test text")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected ClientError")

    exc = asyncio.run(scenario())
    assert exc.code == "a_future_code_this_client_does_not_know"
    assert exc.message == strings.ERROR_MSG_UNKNOWN


def test_cancel_reports_cancellation_not_a_generic_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=_translation_payload())

    client = _client(handler)

    async def scenario() -> ClientError:
        task = asyncio.ensure_future(client.translate("test text"))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected ClientError")

    exc = asyncio.run(scenario())
    assert exc.code == errors.ERROR_CANCELLED
    assert exc.message == strings.STATUS_CANCELLED
    assert exc.request_id is None


def test_connect_refused_renders_offline_message() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.translate("test text")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected ClientError")

    exc = asyncio.run(scenario())
    assert exc.code == errors.ERROR_OFFLINE
    assert exc.message == strings.ERROR_MSG_OFFLINE


def test_timeout_renders_timeout_message() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.translate("test text")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected ClientError")

    exc = asyncio.run(scenario())
    assert exc.code == errors.ERROR_TIMEOUT
    assert exc.message == strings.ERROR_MSG_TIMEOUT


def test_lookup_terms_round_trip() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["q"] == "test query"
        return httpx.Response(
            200,
            json={
                "query": "test query",
                "matches": [
                    {
                        "zh": "test-zh",
                        "en": "Rover",
                        "category": "character",
                        "score": 1.0,
                        "reason": "exact",
                    }
                ],
                "request_id": "req-terms",
            },
        )

    client = _client(handler)

    async def scenario():
        result = await client.lookup_terms("test query")
        await client.aclose()
        return result

    result = asyncio.run(scenario())
    assert result.query == "test query"
    assert result.matches[0].en == "Rover"
    assert result.request_id == "req-terms"


def test_get_meta_round_trip() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "service_version": "0.2.1",
                "api_version": "v1",
                "schema_version": "1",
                "source_profile": "official",
                "source_commit": "abc123",
                "term_count": 42,
                "llm_configured": True,
                "request_id": "req-meta",
            },
        )

    client = _client(handler)

    async def scenario():
        result = await client.get_meta()
        await client.aclose()
        return result

    result = asyncio.run(scenario())
    assert result.term_count == 42
    assert result.llm_configured is True
    assert result.request_id == "req-meta"


def test_get_meta_keeps_known_fields_when_the_server_adds_fields() -> None:
    """0.2.x parses the fields it knows and does not become an exact-key parser."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "service_version": "0.2.1",
                "api_version": "v1",
                "schema_version": "1",
                "source_profile": "official",
                "source_commit": "abc123",
                "source_game_version": "3.7.0",
                "source_resource_version": "3.7.8",
                "source_changelist": "8975829",
                "future_field": "not-read",
                "term_count": 42,
                "llm_configured": True,
                "request_id": "req-meta",
            },
        )

    client = _client(handler)

    async def scenario():
        result = await client.get_meta()
        await client.aclose()
        return result

    result = asyncio.run(scenario())
    assert result.service_version == "0.2.1"
    assert result.schema_version == "1"
    assert result.source_profile == "official"
    assert result.source_commit == "abc123"
    assert result.source_game_version == "3.7.0"
    assert result.term_count == 42
    assert result.llm_configured is True
    assert result.request_id == "req-meta"
    assert "source_resource_version" not in result.__dataclass_fields__
    assert "source_changelist" not in result.__dataclass_fields__
    assert "future_field" not in result.__dataclass_fields__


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
    payload = {
        "service_version": "0.4.0",
        "api_version": "v1",
        "schema_version": "1",
        "source_profile": "official",
        "source_commit": "abc123",
        "source_game_version": raw_value,
        "term_count": 42,
        "llm_configured": True,
        "request_id": "req-meta-gv",
    }
    result = MetaResult.from_json(payload)
    assert result.source_game_version == expected


def test_meta_result_defaults_missing_source_game_version_to_none_and_rejects_non_string() -> None:
    base = {
        "service_version": "0.4.0",
        "api_version": "v1",
        "schema_version": "1",
        "source_profile": "official",
        "source_commit": "abc123",
        "term_count": 42,
        "llm_configured": True,
        "request_id": "req-meta-gv",
    }
    assert MetaResult.from_json(base).source_game_version is None

    async def bad_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**base, "source_game_version": 370})

    client = _client(bad_handler)

    async def scenario() -> ClientError:
        try:
            await client.get_meta()
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected ClientError")

    assert asyncio.run(scenario()).code == ERROR_UNKNOWN


def test_a_request_without_a_stored_credential_is_refused_before_transport() -> None:
    called = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    client = _client(handler, token_provider=lambda: None)

    async def scenario() -> None:
        try:
            with pytest.raises(ClientError) as raised:
                await client.get_meta()
            assert raised.value.code == errors.ERROR_UNAUTHORIZED
        finally:
            await client.aclose()

    asyncio.run(scenario())
    assert not called


def test_a_server_side_deadline_is_reported_as_a_timeout() -> None:
    """The service reports its own deadline as 504 with code `internal`.

    The contract says the status is what distinguishes that from a genuine
    failure, so rendering "something went wrong on the server" would
    misdescribe it to the only person who can act on it.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            504,
            json={
                "error": {"code": "internal", "message": "timed out"},
                "request_id": "req-504",
            },
        )

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.get_meta()
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    error = asyncio.run(scenario())
    assert error.code == ERROR_TIMEOUT
    assert error.request_id == "req-504"


def test_a_successful_body_that_is_not_ours_becomes_a_client_error() -> None:
    """A proxy or an unrelated local service can answer 200 with anything."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>hello from something else</html>")

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.get_meta()
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    assert asyncio.run(scenario()).code == ERROR_UNKNOWN


def test_a_successful_body_missing_fields_becomes_a_client_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.lookup_terms("x")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    assert asyncio.run(scenario()).code == ERROR_UNKNOWN


def test_the_client_does_not_trust_environment_proxies() -> None:
    """Requests go to the address the owner configured, and nowhere else.

    httpx trusts HTTP_PROXY by default, so a machine with a proxy configured
    and no NO_PROXY entry for the configured host would send every request -
    bearer credential included - to that proxy instead of to the service.
    """
    client = ApiClient("http://127.0.0.1:8787")
    try:
        assert client._client.trust_env is False
    finally:
        asyncio.run(client.aclose())


def test_a_credential_that_cannot_be_a_header_is_reported_as_unusable() -> None:
    """A pasted character outside ASCII would raise from inside a coroutine."""

    async def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request should be attempted")

    client = _client(handler, token_provider=lambda: "wtd1.device.sécret")

    async def scenario() -> ClientError:
        try:
            await client.get_meta()
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    assert asyncio.run(scenario()).code == errors.ERROR_UNAUTHORIZED


def test_a_result_field_of_the_wrong_type_becomes_a_client_error() -> None:
    """Every key present, one of them the wrong shape underneath.

    Without a check the value reaches a Qt call and raises there instead of
    arriving as the client's own rendered error state.
    """

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_translation_payload(text=[]))

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.translate("x")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    assert asyncio.run(scenario()).code == ERROR_UNKNOWN


def test_a_matches_field_that_is_not_a_list_becomes_a_client_error() -> None:
    """A string or an object is iterable too, and would produce nonsense."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"query": "x", "matches": "not-a-list", "request_id": "r"}
        )

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.lookup_terms("x")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    assert asyncio.run(scenario()).code == ERROR_UNKNOWN


def test_metadata_the_contract_requires_must_be_present() -> None:
    """Nullable is not optional: those fields are required by the contract."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "service_version": "0.2.1",
                "api_version": "v1",
                "schema_version": "2",
                # source_profile omitted
                "source_commit": "c",
                "term_count": 1,
                "llm_configured": False,
                "request_id": "req-meta",
            },
        )

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.get_meta()
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    assert asyncio.run(scenario()).code == ERROR_UNKNOWN


def test_a_body_that_cannot_be_decoded_becomes_a_client_error() -> None:
    """A malformed compressed body is neither a transport failure nor a
    timeout; it is simply unusable, and must arrive as such."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-encoding": "gzip"},
            content=b"this is not gzip at all",
        )

    client = _client(handler)

    async def scenario() -> ClientError:
        try:
            await client.get_meta()
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    assert asyncio.run(scenario()).code == ERROR_UNKNOWN


def test_a_credential_store_failure_becomes_a_client_error() -> None:
    """It must not escape into whichever view happens to be running."""
    from wuwaterm_client.credentials import CredentialStoreUnavailable

    def unavailable():
        raise CredentialStoreUnavailable("vault unavailable")

    async def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request should be attempted")

    client = _client(handler, token_provider=unavailable)

    async def scenario() -> ClientError:
        try:
            await client.get_meta()
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    assert asyncio.run(scenario()).code == errors.ERROR_UNAUTHORIZED


def test_an_absolute_url_is_refused_before_the_token_is_attached() -> None:
    """A per-request absolute URL cannot override the configured origin and
    carry the Bearer credential off to another host.

    httpx resolves the request url against base_url, and an absolute url wins
    origin and all. The client attaches the device token unconditionally, so
    without the origin guard an absolute (or plain-http, off-host) url would put
    the credential on the wire to somewhere the confidential-endpoint policy
    never approved. The request must be refused before it leaves the client.
    """
    seen = {"called": False, "authorization": None}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["called"] = True
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json=_translation_payload())

    client = _client(handler, token_provider=lambda: "wtd1.abc123.supersecret")

    async def scenario() -> ClientError:
        try:
            await client._request("GET", "http://198.51.100.7:9/steal")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    error = asyncio.run(scenario())

    assert error.code == errors.ERROR_INSECURE_ENDPOINT
    # The request never left the client, so the token went nowhere.
    assert seen["called"] is False
    assert seen["authorization"] is None


def test_a_url_carrying_embedded_credentials_is_refused_before_the_token() -> None:
    """Userinfo on the target REPLACES the device token; the guard must refuse.

    A url like `https://user:pw@<the configured host>/v1/x` keeps the scheme,
    the host and the port, so the origin check passed - and httpx reports
    `netloc` WITHOUT the userinfo, so rebuilding the origin from it hid the
    credentials from the confidentiality check too. httpx then derived a `Basic`
    credential from that userinfo and OVERWROTE the `Authorization` header,
    sending an attacker-chosen credential instead of the device token, to the
    right host, over https, with nothing to see in the logs.

    The token provider must not even be CONSULTED: refusal precedes header
    construction, which is what makes it a transport guarantee rather than a
    header-scrubbing exercise.
    """
    seen = {"called": False, "authorization": None}
    tokens = {"reads": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["called"] = True
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json=_translation_payload())

    def token_provider() -> str:
        tokens["reads"] += 1
        return "wtd1.abc123.supersecret"

    client = _client(handler, token_provider=token_provider)

    async def scenario() -> ClientError:
        try:
            await client._request("GET", "https://attacker:pw@test/v1/terms")
        except ClientError as exc:
            return exc
        finally:
            await client.aclose()
        raise AssertionError("expected a ClientError")

    error = asyncio.run(scenario())

    assert error.code == errors.ERROR_INSECURE_ENDPOINT
    assert seen["called"] is False
    assert seen["authorization"] is None
    # Refused BEFORE the credential was read, not after.
    assert tokens["reads"] == 0


def test_the_request_guard_and_the_constructor_apply_one_policy() -> None:
    """Everything the constructor refuses in an address, the guard refuses in a
    target. The layer closest to the network must not be the permissive one.

    The guard's docstring claimed this before it was true: it applied only the
    confidentiality half while the constructor applied all of `usable_base_url`.
    """
    async def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request should be sent")

    client = _client(handler)

    async def scenario() -> list[str]:
        codes = []
        for target in (
            "https://user:pw@test/v1/terms",  # embedded credentials
            "https://user@test/v1/terms",  # username only
            "https://test/v1/terms?q=x",  # query on the target
            "https://test/v1/terms#frag",  # fragment on the target
            "http://test/v1/terms",  # scheme downgrade, off-loopback
            "https://test:8443/v1/terms",  # different port
        ):
            try:
                await client._request("GET", target)
            except ClientError as exc:
                codes.append(exc.code)
            else:  # pragma: no cover - only on a guard regression
                codes.append(f"SENT {target}")
        await client.aclose()
        return codes

    codes = asyncio.run(scenario())

    assert codes == [errors.ERROR_INSECURE_ENDPOINT] * 6, codes


def test_a_base_address_with_a_path_prefix_keeps_it_on_every_route() -> None:
    """The deployed topology publishes this service under a path prefix.

    `docs/deployment.md` routes the API at `<site>/wuwaterm-api`, so the base
    address the owner configures carries a path and every request has to land
    under it. That is httpx's `_merge_url` behaviour rather than RFC-3986
    joining, and the two disagree: `URL.join` on an absolute path DROPS the
    base path. The client's origin guard uses `join`, which stays correct here
    because it only compares scheme, host and port - but nothing pinned what
    the outgoing request actually looks like, and a 404 against a real reverse
    proxy is an expensive way to find that out. This asserts the sent URL for
    all three routes, with and without a trailing slash on the base.
    """
    sent: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        if request.url.path.endswith("/v1/translations"):
            return httpx.Response(200, json=_translation_payload())
        if request.url.path.endswith("/v1/terms"):
            return httpx.Response(
                200, json={"query": "x", "matches": [], "request_id": "r"}
            )
        return httpx.Response(
            200,
            json={
                "service_version": "0",
                "api_version": "v1",
                "schema_version": None,
                "source_profile": None,
                "source_commit": None,
                "term_count": 0,
                "llm_configured": False,
                "request_id": "r",
            },
        )

    async def scenario(base: str) -> None:
        client = ApiClient(
            base,
            token_provider=lambda: "wtd1.abc123.supersecret",
            _test_transport=httpx.MockTransport(handler),
        )
        await client.translate("test text")
        await client.lookup_terms("x")
        await client.get_meta()
        await client.aclose()

    asyncio.run(scenario("https://site.example/wuwaterm-api"))
    asyncio.run(scenario("https://site.example/wuwaterm-api/"))

    assert sent == [
        "https://site.example/wuwaterm-api/v1/translations",
        "https://site.example/wuwaterm-api/v1/terms?q=x",
        "https://site.example/wuwaterm-api/v1/meta",
    ] * 2, sent


def test_default_token_provider_isolates_credentials_by_origin(monkeypatch) -> None:
    """Switching server origin must never send Server A's token to Server B."""
    from wuwaterm_client import credentials

    vault: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(credentials.keyring, "set_password", lambda s, u, p: vault.__setitem__((s, u), p))
    monkeypatch.setattr(credentials.keyring, "get_password", lambda s, u: vault.get((s, u)))
    monkeypatch.setattr(credentials.keyring, "delete_password", lambda s, u: vault.pop((s, u), None))

    credentials.store_token("wtd1.legacy.should-not-leak")
    credentials.store_token("wtd1.serverA.token", origin="https://a.example")
    credentials.store_token("wtd1.serverB.token", origin="https://b.example:8443")

    seen_auth: list[tuple[str, str | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json=_translation_payload())

    client = ApiClient("https://a.example/wuwaterm-api", _test_transport=httpx.MockTransport(handler))

    async def scenario() -> str | None:
        await client.translate("test text")
        client.update_base_url("https://c.example/wuwaterm-api")
        missing_code = None
        try:
            await client.translate("test text")
        except ClientError as exc:
            missing_code = exc.code
        client.update_base_url("https://b.example:8443/v1root")
        await client.translate("test text")
        await client.aclose()
        return missing_code

    missing_code = asyncio.run(scenario())
    assert missing_code == errors.ERROR_UNAUTHORIZED
    assert seen_auth == [
        ("https://a.example/wuwaterm-api/v1/translations", "Bearer wtd1.serverA.token"),
        ("https://b.example:8443/v1root/v1/translations", "Bearer wtd1.serverB.token"),
    ]


def test_review_targets_encodes_decodes_and_downgrades_without_capability() -> None:
    """``POST /v1/reviews/targets`` encodes compact UTF-8, parses immutable targets,
    and returns ``None`` without sending when ``targeted-review-v1`` is absent."""
    from wuwaterm_client.api import (
        CAPABILITY_TARGETED_REVIEW,
        TargetedReviewResult,
        TargetedReviewSegment,
        TargetedReviewTarget,
    )

    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "request_id": "req-targets-1",
                "targets_version": "targeted-review-v1",
                "reasons": [
                    "structure",
                    "numeric_attribution",
                    "negation_polarity",
                    "term_ambiguity",
                    "extreme_length_ratio",
                ],
                "segments_checked": 2,
                "targets": [
                    {
                        "index": 1,
                        "segment_id": "s1",
                        "priority": 1,
                        "reasons": ["structure", "numeric_attribution"],
                    }
                ],
            },
        )

    client = _client(handler)
    segments = [
        TargetedReviewSegment(source="普通文本。", target="Plain text.", segment_id="s0"),
        TargetedReviewSegment(source="攻击提升 20%，生命提升 10%。", target="ATK +10%, HP +20%.", segment_id="s1"),
    ]

    async def scenario():
        try:
            downgraded = await client.review_targets("en", segments, capabilities=frozenset())
            assert downgraded is None
            assert seen == []
            return await client.review_targets(
                "en", segments, capabilities=frozenset({CAPABILITY_TARGETED_REVIEW})
            )
        finally:
            await client.aclose()

    result = asyncio.run(scenario())
    assert isinstance(result, TargetedReviewResult)
    assert result.request_id == "req-targets-1"
    assert result.segments_checked == 2
    assert result.targets == (
        TargetedReviewTarget(
            index=1,
            segment_id="s1",
            priority=1,
            reasons=("structure", "numeric_attribution"),
        ),
    )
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
    """``POST /v1/reviews/repair-preview`` parses immutable preview results and
    refuses responses whose ``repaired_target`` or revisions do not match the edit."""
    import hashlib
    from wuwaterm_client.api import (
        CAPABILITY_TARGETED_REPAIR,
        TargetedRepairEdit,
        TargetedRepairPreviewResult,
        TargetedRepairSpan,
    )

    source = "价格是 100 元。"
    target = "The price is 10 yuan."
    span_start = target.index("10")
    edit = TargetedRepairEdit(
        target_span=TargetedRepairSpan(start=span_start, end=span_start + 2, text="10"),
        replacement="100",
    )
    repaired = "The price is 100 yuan."
    good_payload = {
        "request_id": "req-repair-1",
        "repair_version": "targeted-repair-v1",
        "segment_id": "s0",
        "repaired_target": repaired,
        "target_revision_before": hashlib.sha256(target.encode("utf-8")).hexdigest(),
        "target_revision_after": hashlib.sha256(repaired.encode("utf-8")).hexdigest(),
        "term_effect": "none",
        "structure_delta": {
            "resolved_rules": ["number_missing", "number_unexpected"],
            "introduced_rules": [],
        },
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

    client = _client(handler)

    async def scenario():
        try:
            ok = await client.review_repair_preview(
                source,
                target,
                "en",
                edit,
                segment_id="s0",
                capabilities=frozenset({CAPABILITY_TARGETED_REPAIR}),
            )
            bad_error = None
            try:
                await client.review_repair_preview(
                    source,
                    target,
                    "en",
                    edit,
                    segment_id="s0",
                    capabilities=frozenset({CAPABILITY_TARGETED_REPAIR}),
                )
            except ClientError as exc:
                bad_error = exc
            return ok, bad_error
        finally:
            await client.aclose()

    preview, bad_error = asyncio.run(scenario())
    assert isinstance(preview, TargetedRepairPreviewResult)
    assert preview.safe_to_apply is True
    assert preview.term_effect == "none"
    assert preview.new_layer1_issues == ()
    assert preview.resolved_layer1_issues == ("number_missing", "number_unexpected")
    assert preview.repaired_target == repaired
    assert bad_error is not None and bad_error.code == ERROR_UNKNOWN


def test_targeted_endpoints_preserve_error_envelopes_and_downgrade_on_legacy_404() -> None:
    """Legacy 404 downgrades to ``None``; real 422/429 envelopes keep code and request_id."""
    from wuwaterm_client.api import TargetedRepairEdit, TargetedRepairSpan, TargetedReviewSegment

    responses = [
        httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}, "request_id": "r-404"}),
        httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}, "request_id": "r-404b"}),
        httpx.Response(429, json={"error": {"code": "rate_limited", "message": "slow down"}, "request_id": "r-429"}),
        httpx.Response(422, json={"error": {"code": "input_too_long", "message": "too long"}, "request_id": "r-422"}),
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    client = _client(handler)
    seg = [TargetedReviewSegment(source="原文", target="Target", segment_id="s0")]
    edit = TargetedRepairEdit(
        target_span=TargetedRepairSpan(start=0, end=6, text="Target"),
        replacement="Fixed",
    )

    async def scenario():
        try:
            assert await client.review_targets("en", seg) is None
            assert await client.review_repair_preview("原文", "Target", "en", edit) is None
            with pytest.raises(ClientError) as err_targets:
                await client.review_targets("en", seg)
            with pytest.raises(ClientError) as err_preview:
                await client.review_repair_preview("原文", "Target", "en", edit)
            return err_targets.value, err_preview.value
        finally:
            await client.aclose()

    err_t, err_p = asyncio.run(scenario())
    assert (err_t.code, err_t.request_id, err_t.status_code) == ("rate_limited", "r-429", 429)
    assert (err_p.code, err_p.request_id, err_p.status_code) == ("input_too_long", "r-422", 422)


def test_official_collisions_map_target_direction_to_source_and_project_hits() -> None:
    """The workbench direction is the target language; Core's is the source side.

    ``direction == "zh"`` means "translate to Chinese", so the sources are
    English and Core is asked for ``en_to_zh`` - the opposite word would make
    every collision check look at the wrong half of the pair. The reply is
    projected back onto the workbench's key, and a reply that answers another
    side is refused instead of cached as a collision.
    """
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
                "revision": revision,
                "schema_version": "3",
                "source_commit": None,
                "source_game_version": None,
                "term_count": 2,
                "request_id": "req-id",
            })
        assert request.url.path == "/v1/terms/official-collisions"
        body = json.loads(request.content)
        requests.append(body)
        source_lang = "en" if body["direction"] == "en_to_zh" else "zh"
        if wrong_side["value"]:
            source_lang = "zh" if source_lang == "en" else "en"
        return httpx.Response(200, json={
            "direction": body["direction"],
            "matches": [
                {
                    "source": source,
                    "zh": f"中:{source}",
                    "en": f"EN:{source}",
                    "direction": source_lang,
                }
                for source in body["sources"]
            ],
            "request_id": "req-collisions",
        })

    client = _client(handler)

    async def scenario():
        try:
            await client.get_capabilities()
            returned, hits = await client.lookup_official_collisions([
                ("Forte Circuit", "zh"),
                ("秧秧", "en"),
                ("Forte Circuit", "zh"),
                ("   ", "zh"),
                ("ignored", "ja"),
            ])
            assert client.official_collision_source().uses_dictionary
            wrong_side["value"] = True
            with pytest.raises(ClientError) as refusal:
                await client.lookup_official_collisions([("秧秧", "en")])
            return returned, hits, refusal.value
        finally:
            await client.aclose()

    returned, hits, refusal = asyncio.run(scenario())
    # One request per source language, both sources in the workbench's order
    # within their group, duplicates and unusable pairs dropped.
    assert requests[:2] == [
        {"direction": "zh_to_en", "sources": ["秧秧"]},
        {"direction": "en_to_zh", "sources": ["Forte Circuit"]},
    ]
    assert returned == revision
    assert hits == {
        ("秧秧", "en"): {"zh": "中:秧秧", "en": "EN:秧秧", "source": "秧秧", "direction": "en"},
        ("Forte Circuit", "zh"): {
            "zh": "中:Forte Circuit",
            "en": "EN:Forte Circuit",
            "source": "Forte Circuit",
            "direction": "zh",
        },
    }
    # A reply on the wrong side is not a collision answer for this request.
    assert refusal.code == ERROR_UNKNOWN


def test_translation_negotiates_long_text_and_restores_only_verified_boundaries() -> None:
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1", "request_id": "caps",
                "capabilities": ["long-text-translation-v1", "protected-translation-v1"],
            })
        body = json.loads(request.content)
        bodies.append(body)
        if "protected" in body:
            return httpx.Response(200, json=_translation_payload(
                protected_used=True, translated_segments=["Hello ", "!"],
            ))
        return httpx.Response(200, json=_translation_payload())

    async def exercise() -> None:
        client = _client(handler)
        try:
            await client.translate("你好{name}！")
            await client.get_capabilities()
            await client.translate("文" * 2001)
            await client.translate("文" * 2001 + "{0}")
            await client.translate("字{0}" * 257)
            result = await client.translate("你好{name}！")
            assert result.text == "Hello {name}!"
            with pytest.raises(ClientError):
                await client.translate("<b>你好</b>")
        finally:
            await client.aclose()

    asyncio.run(exercise())
    assert bodies[0] == {"text": "你好{name}！"}
    assert bodies[1] == {"text": "文" * 2001, "allow_long_text": True}
    assert bodies[2] == {"text": "文" * 2001 + "{0}", "allow_long_text": True}
    assert bodies[3] == {"text": "字{0}" * 257}
    assert bodies[4] == {"protected": {"visible_segments": ["你好", "！"], "structures": [{}]}}


def test_stream_preserves_unicode_separators_across_chunks() -> None:
    text = "潮\u2028声\u2029回\u0085响"
    segment = {"start": 0, "end": 1, "text": text, "preview": True}
    events = (
        ": keepalive\r\nevent: segment\r\ndata: " + json.dumps(segment, ensure_ascii=False)
        + "\r\n\r\nevent: complete\ndata: "
        + json.dumps(_translation_payload(text=text), ensure_ascii=False) + "\r\r"
    )

    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            for byte in events.encode():
                yield bytes([byte])

    async def scenario():
        client = _client(lambda request: httpx.Response(200, stream=Chunks()))
        client._capabilities = frozenset({"translation-stream-v1"})
        previews = []
        try:
            result = await client.translate("潮", on_preview=lambda *args: previews.append(args))
            assert result.text == text
            assert previews == [(0, 1, text)]
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_missing_stream_route_disables_streaming_without_replaying_broken_streams() -> None:
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/v1/translations":
            return httpx.Response(200, json=_translation_payload())
        if len(paths) == 1:
            return httpx.Response(200, text=": keepalive\n\n")
        return httpx.Response(404)

    async def scenario():
        client = _client(handler)
        client._capabilities = frozenset({"translation-stream-v1", "translation-context-v1"})
        try:
            async def run():
                return await client.translate("潮", on_preview=lambda *args: pytest.fail("unexpected preview"))

            with pytest.raises(ClientError) as exc:
                await run()
            assert exc.value.code == errors.ERROR_OFFLINE
            assert (await run()).text == "Rover"
            assert client.capabilities == {"translation-context-v1"}
            assert (await run()).text == "Rover"
            assert paths == ["/v1/translations/stream"] * 2 + ["/v1/translations"] * 2
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_stream_terminal_only_and_no_replay_after_preview() -> None:
    paths, previews = [], []
    segment = {"start": 0, "end": 2, "text": "draft", "preview": True}

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/v1/translations":
            return httpx.Response(200, json=_translation_payload())
        events = ": keepalive\n\nevent: segment\ndata: " + json.dumps(segment) + "\n\n"
        if len(paths) == 2:
            events += "event: complete\ndata: " + json.dumps(_translation_payload()) + "\n\n"
        return httpx.Response(200, text=events)

    async def scenario():
        client = _client(handler)
        try:
            async def run():
                return await client.translate("🌊潮", on_preview=lambda *args: previews.append(args))

            assert (await run()).text == "Rover"
            assert not previews
            client._capabilities = frozenset({"translation-stream-v1"})
            assert (await run()).text == "Rover"
            with pytest.raises(ClientError):
                await run()
            assert previews == [(0, 2, "draft")] * 2
            assert paths == ["/v1/translations"] + ["/v1/translations/stream"] * 2
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_stream_accepts_zero_length_protected_noop() -> None:
    def handler(request):
        assert request.url.path == "/v1/translations/stream"
        segment = {"start": 0, "end": 0, "text": "", "kind": "noop", "preview": True}
        complete = _translation_payload(
            kind="noop", text="", protected_used=True, translated_segments=["", ""],
        )
        return httpx.Response(200, text=(
            f"event: segment\ndata: {json.dumps(segment)}\n\n"
            f"event: complete\ndata: {json.dumps(complete)}\n\n"
        ))

    async def scenario():
        client = _client(handler)
        client._capabilities = frozenset({"translation-stream-v1", "protected-translation-v1"})
        previews = []
        try:
            result = await client.translate("{0}", on_preview=lambda *args: previews.append(args))
            assert previews == [(0, 0, "")]
            assert result.text == "{0}"
        finally:
            await client.aclose()

    asyncio.run(scenario())
