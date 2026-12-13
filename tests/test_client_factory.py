"""The workbench gets one client constructor, chosen from one setting."""

from __future__ import annotations

from pathlib import Path

from wuwaterm_client.api import ApiClient
from wuwaterm_client.client_factory import client_mode, create_api_client
from wuwaterm_client.config import ClientConfig, config_path
from wuwaterm_client.local_core_client import LocalCoreClient


def test_a_new_configuration_is_direct() -> None:
    config = ClientConfig()
    assert client_mode(config) == "direct"
    assert isinstance(create_api_client(config), LocalCoreClient)


def test_remote_mode_gets_the_http_client() -> None:
    config = ClientConfig(mode="remote", base_url="http://127.0.0.1:8787")
    assert client_mode(config) == "remote"
    assert isinstance(create_api_client(config), ApiClient)


def test_an_address_alone_is_remote_after_loading(tmp_path: Path) -> None:
    """The migration happens in load(), so the factory only reads the result."""
    config_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    config_path(tmp_path).write_text(
        '{"base_url": "https://api.example.invalid"}', encoding="utf-8"
    )

    assert isinstance(create_api_client(ClientConfig.load(tmp_path)), ApiClient)
