"""The API-version compatibility contract, driven through the real refresh."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest

pytest.importorskip("PySide6")

import wuwaterm_client  # noqa: E402
from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client.api import SUPPORTED_API_VERSIONS, ApiClient  # noqa: E402
from wuwaterm_client.ui.components import Banner, ProgressLine  # noqa: E402
from wuwaterm_client.ui.error_presentation import SEVERITY_WARN  # noqa: E402
from wuwaterm_client.ui.status_view import StatusView  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


class _MetaService:
    def __init__(self, api_version: str = "v1") -> None:
        self.api_version = api_version
        self.version = "0.32.0"
        self.asked: list[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.path)
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"api_version": "v1", "capabilities": [], "request_id": "c"})
        return httpx.Response(
            200,
            json={
                "service_version": self.version,
                "api_version": self.api_version,
                "schema_version": "1",
                "source_profile": "arikatsu",
                "source_commit": "6ce8d5e",
                "term_count": 10951,
                "llm_configured": True,
                "request_id": "req-meta-compat",
            },
        )


def _client(service: _MetaService, base_url: str | None = "https://test") -> ApiClient:
    return ApiClient(
        base_url,
        _test_transport=httpx.MockTransport(service),
        token_provider=lambda: "wtd1.device.secret",
    )


def _banner(view: StatusView) -> Banner:
    found = view.findChild(Banner)
    assert found is not None
    return found


def _progress(view: StatusView) -> ProgressLine:
    found = view.findChild(ProgressLine)
    assert found is not None
    return found


async def _refresh(view: StatusView) -> None:
    view.refresh_button.click()
    for _ in range(100):
        await asyncio.sleep(0)
        if view.refresh_button.isEnabled() and not _progress(view).is_running():
            return


def test_supported_versions_is_exactly_v1() -> None:
    assert SUPPORTED_API_VERSIONS == ("v1",)


def test_supported_versions_agrees_with_the_committed_server_contract(contract_source) -> None:
    core_root = contract_source("core")
    source = (core_root / "src" / "wuwaterm_api" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^API_VERSION\s*=\s*"([^"]+)"', source, re.MULTILINE)
    assert match is not None and SUPPORTED_API_VERSIONS == (match.group(1),)

    document = json.loads((core_root / "docs" / "api" / "openapi.json").read_text(encoding="utf-8"))
    versioned = [path for path in document["paths"] if path.startswith("/v")]
    assert versioned and all(path.startswith(f"/{match.group(1)}/") for path in versioned)


def test_the_package_version_and_the_declared_version_agree() -> None:
    declared = re.search(
        r'^version\s*=\s*"([^"]+)"',
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert declared is not None and declared.group(1) == wuwaterm_client.__version__


def test_a_supported_api_version_renders_the_facts_and_warns_about_nothing(qapp) -> None:
    service = _MetaService("v1")
    view = StatusView(_client(service))

    asyncio.run(_refresh(view))
    banner = _banner(view)
    assert service.asked == ["/v1/meta"]
    assert (view.service_version_value.text(), view.term_count_value.text(), view.data_profile_value.text()) == (
        "0.32.0", "10951", "arikatsu",
    )
    assert banner.is_showing() is False and banner.message_text == ""


def test_unsupported_api_version_warns_beside_facts_and_clears_on_good_refresh(qapp) -> None:
    service = _MetaService("v2")
    view = StatusView(_client(service))
    banner = _banner(view)

    async def scenario() -> None:
        await _refresh(view)
        assert service.asked == ["/v1/meta"]
        assert _progress(view).is_running() is False and view.refresh_button.isEnabled() is True
        assert banner.is_showing() is True
        assert banner.message_text == strings.STATUS_API_VERSION_UNSUPPORTED.format(reported="v2", supported="v1")
        assert "v2" in banner.message_text and "v1" in banner.message_text and "{" not in banner.message_text
        assert banner.property("severity") == SEVERITY_WARN and banner.request_id == "req-meta-compat"
        assert (view.service_version_value.text(), view.term_count_value.text(), view.data_profile_value.text()) == (
            "0.32.0", "10951", "arikatsu",
        )
        assert view.status_label.text() == strings.STATUS_BAR_DONE

        service.api_version = "v1"
        await _refresh(view)

    asyncio.run(scenario())
    assert service.asked == ["/v1/meta", "/v1/meta"]
    assert banner.is_showing() is False and banner.message_text == ""
    assert view.service_version_value.text() == "0.32.0"


def test_an_unconfigured_client_still_sends_nothing(qapp) -> None:
    service = _MetaService("v1")
    view = StatusView(_client(service, base_url=None))

    async def scenario() -> None:
        view.refresh_button.click()
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert service.asked == [] and _banner(view).is_showing() is False


@pytest.mark.parametrize("version", ["0.33.0", "0.34.0rc1", "0.33.0.post1", "0.34.0.dev1", "unknown"])
def test_old_core_reports_upgrade_and_rechecks_before_next_request(qapp, version) -> None:
    service = _MetaService()
    service.version = "0.31.9"
    client = _client(service)
    view = StatusView(client)
    banner = _banner(view)

    async def scenario() -> None:
        await _refresh(view)
        assert "0.32.0" in banner.message_text
        assert view.status_label.text() != strings.STATUS_LOADING
        service.version = version
        assert await client.get_capabilities() == frozenset()
        assert service.asked == ["/v1/meta", "/v1/meta", "/v1/capabilities"]
        service.version = "0.32.0"
        await _refresh(view)
        assert view.service_version_value.text() == "0.32.0"
        assert not banner.is_showing()

    asyncio.run(scenario())
