"""The window has to show which server it is talking to, or that it has none."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QDialog, QPushButton, QWidget  # noqa: E402
from ui_navigation import assert_three_areas_reachable

from wuwaterm_client import config as config_module, credentials, strings  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
from wuwaterm_client.errors import ERROR_OFFLINE, ClientError  # noqa: E402
from wuwaterm_client.ui import main_window as main_window_module  # noqa: E402
from wuwaterm_client.ui.components import Banner  # noqa: E402
from wuwaterm_client.ui.first_run_dialog import FirstRunDialog  # noqa: E402
from wuwaterm_client.ui.main_window import MainWindow, endpoint_status_text  # noqa: E402
from wuwaterm_client.ui.settings_dialog import SettingsDialog  # noqa: E402

CONFIGURED = "https://api.example.invalid/wuwaterm-api"


def _visible_texts(window: MainWindow) -> list[str]:
    texts: list[str] = []
    for widget in window.findChildren(QWidget):
        if not widget.isVisibleTo(window):
            continue
        for attribute in ("text", "toPlainText", "currentText", "placeholderText"):
            reader = getattr(widget, attribute, None)
            if not callable(reader):
                continue
            try:
                value = reader()
            except TypeError:
                continue
            if isinstance(value, str) and value.strip():
                texts.append(value.strip())
    return texts


def _accepting_dialog(config: ClientConfig):
    class _AcceptedDialog:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_config(self):
            return config

    return _AcceptedDialog


def _fake_vault(monkeypatch) -> dict[tuple[str, str], str]:
    vault: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(credentials.keyring, "set_password", lambda s, u, p: vault.__setitem__((s, u), p))
    monkeypatch.setattr(credentials.keyring, "get_password", lambda s, u: vault.get((s, u)))
    monkeypatch.setattr(credentials.keyring, "delete_password", lambda s, u: vault.pop((s, u), None))
    return vault


def _apply_via_settings(window: MainWindow, monkeypatch, cfg: ClientConfig) -> None:
    monkeypatch.setattr(main_window_module, "SettingsDialog", _accepting_dialog(cfg))
    window.settings_button.click()


def test_the_state_logic_distinguishes_the_two_cases() -> None:
    unconfigured = endpoint_status_text(None)
    configured = endpoint_status_text(CONFIGURED)

    assert unconfigured == strings.ENDPOINT_NOT_CONFIGURED
    assert unconfigured != configured
    assert CONFIGURED in configured
    assert "设置" in unconfigured and "尚未配置" in unconfigured


def test_the_window_shows_configured_and_unconfigured_endpoint_states(qapp, monkeypatch) -> None:
    monkeypatch.setattr(main_window_module, "has_token", lambda: True)

    configured = MainWindow(ClientConfig(base_url=CONFIGURED))
    assert configured.endpoint_chip.is_configured is True
    assert configured.endpoint_chip.address_text == CONFIGURED
    assert configured.endpoint_chip.accessibleName() == endpoint_status_text(CONFIGURED)
    assert CONFIGURED in configured.endpoint_chip.accessibleName()
    assert configured.global_banner.is_showing() is False

    window = MainWindow(ClientConfig(mode="remote"))
    assert window.endpoint_chip.is_configured is False
    assert window.endpoint_chip.address_text == strings.ENDPOINT_CHIP_NO_ADDRESS
    assert window.endpoint_chip.accessibleName() == strings.ENDPOINT_NOT_CONFIGURED
    assert "127.0.0.1" not in window.endpoint_chip.accessibleName()
    assert "127.0.0.1" not in window.endpoint_chip.address_text
    assert window.api_client.is_configured is False
    assert window.global_banner.is_showing() is True
    assert window.global_banner.message_text == strings.GLOBAL_BANNER_NOT_CONFIGURED
    assert window.endpoint_button.text() == strings.WORKBENCH_ENDPOINT_UNCONFIGURED
    assert window.stack.currentWidget() is window.manuscript_view
    assert not window.setup_card.isVisibleTo(window)
    assert not window.global_banner.isVisibleTo(window)
    window.show_page(main_window_module.PAGE_TERMS)
    assert not window.global_banner.isVisibleTo(window)
    assert window.endpoint_button.isVisibleTo(window)
    assert not window.terms_view.search_button.isEnabled()
    assert_three_areas_reachable(window)


def test_request_id_visibility_for_unconfigured_pages_and_missing_id_errors(qapp, monkeypatch) -> None:
    monkeypatch.setattr(main_window_module, "has_token", lambda: True)
    window = MainWindow(ClientConfig())
    window.show()
    violations: dict[str, list[str]] = {}
    for name, page in (
        ("terms", main_window_module.PAGE_TERMS),
        ("translate", main_window_module.PAGE_TRANSLATE),
        ("status", main_window_module.PAGE_STATUS),
    ):
        window.show_page(page)
        qapp.processEvents()
        bad = [
            text for text in _visible_texts(window)
            if strings.REQUEST_ID_ROW_LABEL in text or text == strings.REQUEST_ID_PLACEHOLDER
        ]
        if bad:
            violations[name] = bad
    window.hide()
    assert not violations, f"未配置页面显示了从未发生过的请求 ID:{violations}"

    configured = MainWindow(ClientConfig(base_url=CONFIGURED))
    configured.show_page(main_window_module.PAGE_TRANSLATE)
    configured.show()
    configured.manuscript_view.show_translation_error(ClientError(ERROR_OFFLINE))
    qapp.processEvents()

    diag_buttons = [
        b for b in configured.manuscript_view.llm_hint_banner.findChildren(QPushButton)
        if b.isVisibleTo(configured) and b.text() == strings.TRANSLATE_DIAGNOSTICS
    ]
    assert diag_buttons
    diag_buttons[0].click()
    qapp.processEvents()
    visible = _visible_texts(configured)
    configured.hide()
    assert strings.REQUEST_ID_LABEL.format(request_id=strings.REQUEST_ID_PLACEHOLDER) in visible


@pytest.mark.parametrize("hint", ["model", "dictionary"])
def test_edit_keeps_setup_hint_that_replaced_a_translation_error(qapp, hint, monkeypatch) -> None:
    window = MainWindow(ClientConfig(mode="direct"))
    view = window.manuscript_view
    monkeypatch.setattr(view, "confirm_discard", lambda: True)
    try:
        view.source_edit.insertPlainText("甲")
        view.show_translation_error(ClientError(ERROR_OFFLINE))
        if hint == "model":
            view.show_llm_not_configured_hint()
            expected = strings.DIRECT_LLM_MISSING_KEY_BANNER
        else:
            view.translate_button.click()
            expected = view.llm_hint_banner.message_text
            assert expected and expected != strings.ERROR_MSG_OFFLINE
        view.source_edit.insertPlainText("今汐")
        assert view.llm_hint_banner.is_showing()
        assert view.llm_hint_banner.message_text == expected
    finally:
        window.close()


def test_setting_valid_and_refused_addresses_updates_window_atomically(qapp, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(main_window_module, "has_token", lambda: True)

    window = MainWindow(ClientConfig(mode="remote"))
    assert window.endpoint_chip.is_configured is False
    assert window.endpoint_chip.accessibleName() == strings.ENDPOINT_NOT_CONFIGURED

    _apply_via_settings(window, monkeypatch, ClientConfig(mode="remote", base_url=CONFIGURED))
    assert window.endpoint_chip.is_configured is True
    assert window.endpoint_chip.address_text == CONFIGURED
    assert window.endpoint_chip.accessibleName() == endpoint_status_text(CONFIGURED)
    assert window.api_client.is_configured is True
    assert window.global_banner.message_text != strings.GLOBAL_BANNER_NOT_CONFIGURED
    assert window.setup_card.isVisibleTo(window) is False
    assert ClientConfig.load(tmp_path).base_url == CONFIGURED

    # Refused address leaves the live address untouched and shows the refusal banner.
    _apply_via_settings(window, monkeypatch, ClientConfig(base_url="http://198.51.100.7:8787"))
    assert window.global_banner.is_showing() is True
    assert window.global_banner.message_text == strings.ERROR_MSG_INSECURE_ENDPOINT
    assert window.endpoint_chip.is_configured is True
    assert window.endpoint_chip.address_text == CONFIGURED
    assert window.endpoint_chip.accessibleName() == endpoint_status_text(CONFIGURED)


def test_changing_address_cancels_inflight_work_while_timeout_or_refusal_preserves_it(
    qapp, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(main_window_module, "has_token", lambda: True)

    async def scenario() -> None:
        started_translate = asyncio.Event()
        started_terms = asyncio.Event()
        started_status = asyncio.Event()
        cancelled: list[str] = []

        async def slow_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/v1/capabilities"):
                return httpx.Response(
                    200,
                    json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "cap"},
                )
            if path.endswith("/v1/documents/translations"):
                started_translate.set()
            elif path.endswith("/v1/terms"):
                started_terms.set()
            elif path.endswith("/v1/meta"):
                started_status.set()
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.append(path)
                raise
            return httpx.Response(200, json={})

        window = MainWindow(ClientConfig(base_url=CONFIGURED, request_timeout_seconds=5.0))
        slow_client = ApiClient(
            CONFIGURED,
            token_provider=lambda: "wtd1.device.secret",
            _test_transport=httpx.MockTransport(slow_handler),
        )
        window.api_client = slow_client
        for view in (window.manuscript_view, window.terms_view, window.status_view):
            view.set_api_client(slow_client)

        window.manuscript_view.source_edit.insertPlainText("今汐")
        window.manuscript_view.translate_button.click()
        window.terms_view.query_edit.setText("今汐")
        window.terms_view.search_button.click()
        window.status_view.refresh_button.click()
        await asyncio.wait_for(
            asyncio.gather(started_translate.wait(), started_terms.wait(), started_status.wait()),
            timeout=5,
        )
        window.manuscript_view.target_edit.insertPlainText("Jinhsi")
        window.status_view.service_version_value.setText("0.2.1")
        window.status_view.term_count_value.setText("1234")

        # Same address with new timeout does NOT cancel in-flight translation/terms/status work.
        _apply_via_settings(window, monkeypatch, ClientConfig(base_url=CONFIGURED, request_timeout_seconds=42.0))
        await asyncio.sleep(0)
        assert cancelled == []
        assert window.manuscript_view.target_edit.raw_text() == "Jinhsi"
        assert window.config.request_timeout_seconds == 42.0

        # Refused address does NOT cancel in-flight translation/terms/status work.
        _apply_via_settings(window, monkeypatch, ClientConfig(base_url="http://198.51.100.7:8787"))
        await asyncio.sleep(0)
        assert cancelled == []
        assert window.global_banner.message_text == strings.ERROR_MSG_INSECURE_ENDPOINT

        # Real address change cancels all three in-flight requests and clears stale answers.
        _apply_via_settings(window, monkeypatch, ClientConfig(base_url="https://other.example.invalid"))
        await asyncio.sleep(0)
        assert sorted(cancelled) == [
            "/wuwaterm-api/v1/documents/translations",
            "/wuwaterm-api/v1/meta",
            "/wuwaterm-api/v1/terms",
        ]
        assert window.manuscript_view.target_edit.raw_text() == "Jinhsi"
        assert window.manuscript_view.status_label.text() == strings.MANUSCRIPT_ENDPOINT_CHANGED
        assert window.status_view.status_label.text() == ""
        assert "0.2.1" not in window.status_view.service_version_value.text()
        assert "1234" not in window.status_view.term_count_value.text()
        assert window.endpoint_chip.address_text == "https://other.example.invalid"
        assert window.endpoint_chip.accessibleName() == endpoint_status_text("https://other.example.invalid")
        assert window.global_banner.message_text == strings.ENDPOINT_CHANGED_BANNER
        await slow_client.aclose()

        # Pre-populate a non-empty terms result and confirm an address change actually clears it.
        async def terms_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "query": "今汐",
                    "request_id": "req-old",
                    "matches": [
                        {"zh": f"今汐{i}", "en": f"Jinhsi{i}", "category": "resonator", "score": 1.0, "reason": "exact"}
                        for i in range(4)
                    ],
                },
            )

        terms_client = ApiClient(
            "https://other.example.invalid",
            token_provider=lambda: "wtd1.device.secret",
            _test_transport=httpx.MockTransport(terms_handler),
        )
        window.api_client = terms_client
        window.terms_view.set_api_client(terms_client)
        window.terms_view.query_edit.setText("今汐")
        window.terms_view.search_button.click()
        for _ in range(100):
            await asyncio.sleep(0)
            if window.terms_view.table.model().rowCount() == 4:
                break
        assert window.terms_view.table.model().rowCount() == 4

        _apply_via_settings(window, monkeypatch, ClientConfig(base_url="https://third.example.invalid"))
        await asyncio.sleep(0)
        assert window.terms_view.table.model().rowCount() == 0
        await terms_client.aclose()

    asyncio.run(scenario())


def test_settings_dialog_empty_default_and_origin_scoped_credentials(qapp, tmp_path, monkeypatch) -> None:
    empty_dialog = SettingsDialog(ClientConfig())
    assert empty_dialog.base_url_edit.text() == ""
    assert empty_dialog.base_url_edit.placeholderText()
    assert empty_dialog.result_config().base_url is None

    vault = _fake_vault(monkeypatch)
    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    credentials.store_token("wtd1.legacy.secret")

    window = MainWindow(ClientConfig(base_url="https://a.example/api"))
    assert vault == {(credentials.SERVICE_NAME, "device-token@https://a.example"): "wtd1.legacy.secret"}
    assert window.status_view.credential_status_value.text() == strings.SETTINGS_TOKEN_STATUS_STORED

    dialog = SettingsDialog(ClientConfig(base_url="https://a.example/api"))
    assert dialog.credential_status_label.text() == strings.SETTINGS_TOKEN_STATUS_STORED

    dialog.base_url_edit.setText("https://b.example/api")
    assert dialog.credential_status_label.text() == strings.SETTINGS_TOKEN_STATUS_MISSING
    assert dialog.enter_token_button.text() == strings.SETTINGS_ENTER_TOKEN_BUTTON

    for bad_url in ("http://198.51.100.7:8787", ""):
        dialog.base_url_edit.setText(bad_url)
        assert dialog.credential_status_label.text() == strings.SETTINGS_TOKEN_STATUS_MISSING
        dialog.enter_token_button.click()
        assert dialog.base_url_error.is_showing()
        dialog.base_url_edit.setText("https://a.example/api")
        dialog.base_url_edit.setText(bad_url)
        dialog.forget_token_button.click()
        assert dialog.base_url_error.is_showing()
        assert vault == {(credentials.SERVICE_NAME, "device-token@https://a.example"): "wtd1.legacy.secret"}

    dialog.base_url_edit.setText("HTTPS://A.EXAMPLE:443/other/")
    assert not dialog.base_url_error.is_showing()
    assert dialog.credential_status_label.text() == strings.SETTINGS_TOKEN_STATUS_STORED

    monkeypatch.setattr(ClientConfig, "save", lambda self: None)
    _apply_via_settings(window, monkeypatch, ClientConfig(base_url="https://b.example/api"))
    assert window.status_view.credential_status_value.text() == strings.SETTINGS_TOKEN_STATUS_MISSING
    window.close()


def test_setup_card_is_visible_on_online_pages_only_until_paired_or_dismissed(qapp, tmp_path, monkeypatch) -> None:
    _fake_vault(monkeypatch)
    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)

    window = MainWindow(ClientConfig(mode="remote"))
    try:
        assert window.stack.currentWidget() is window.manuscript_view
        assert window.setup_card.isVisibleTo(window) is False
        assert window.manuscript_view.inspector.isHidden()
        window.manuscript_view.inspector_button.click()
        assert window.manuscript_view.terms_page.inspector_connect_button.isVisibleTo(window.manuscript_view) is True

        for page in (main_window_module.PAGE_TERMS, main_window_module.PAGE_STATUS):
            window.show_page(page)
            assert window.setup_card.isVisibleTo(window) is True
            assert window.setup_card.title_text == strings.SETUP_CARD_TITLE

        buttons = window.setup_card.findChildren(QPushButton)
        assert [b.text() for b in buttons] == [strings.SETUP_CARD_CONNECT_BUTTON, strings.SETUP_CARD_DISMISS_BUTTON]

        buttons[1].click()
        assert window.setup_card.isVisibleTo(window) is False
        window.show_page(main_window_module.PAGE_TERMS)
        assert window.setup_card.isVisibleTo(window) is False

        _apply_via_settings(window, monkeypatch, ClientConfig(base_url=CONFIGURED))
        assert window.endpoint_button.text() == strings.WORKBENCH_ENDPOINT_NEEDS_TOKEN
        assert window.setup_card.isVisibleTo(window) is True

        class _TokenDialog:
            def __init__(self, *args, **kwargs):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def token(self):
                return "wtd1.device.secret"

        monkeypatch.setattr(main_window_module, "TokenDialog", _TokenDialog)
        window.enter_token()
        assert window.setup_card.isVisibleTo(window) is False
        assert window.endpoint_button.text() == strings.WORKBENCH_ENDPOINT_CONFIGURED
        assert window.manuscript_view.terms_page.inspector_connect_button.isVisibleTo(window.manuscript_view) is False
    finally:
        window.close()


def test_first_run_dialog_tests_connection_and_validates_url(qapp) -> None:
    seen: list[tuple[str, str]] = []

    async def fake_test_connection(base_url: str, token: str):
        seen.append((base_url, token))

        async def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path.endswith("/v1/meta")
            assert request.headers["Authorization"] == f"Bearer {token}"
            if token == "bad":
                return httpx.Response(401, json={"error": {"code": "unauthorized"}, "request_id": "req-401"})
            return httpx.Response(
                200,
                json={
                    "service_version": "0.32.0", "api_version": "v1", "schema_version": "1",
                    "source_profile": "full", "source_commit": "abcdef1234567890",
                    "term_count": 4321, "llm_configured": True, "request_id": "req-meta-1",
                },
            )

        client = ApiClient(base_url, token_provider=lambda: token, _test_transport=httpx.MockTransport(handler))
        try:
            return await client.get_meta()
        finally:
            await client.aclose()

    dialog = FirstRunDialog(initial_mode="remote", connection_tester=fake_test_connection)
    banner = dialog.findChild(Banner)
    assert banner is not None

    dialog.base_url_edit.setText("http://198.51.100.7:8787")
    dialog.token_edit.setText("wtd1.secret")
    dialog.test_connection_button.click()
    assert dialog.base_url_error.is_showing() is True and seen == []

    dialog.base_url_edit.setText("http://127.0.0.1:8788")
    dialog.token_edit.setText("bad")
    dialog.test_connection_button.click()
    assert dialog.base_url_error.is_showing() is False
    assert banner.is_showing() is True and strings.ERROR_MSG_UNAUTHORIZED in banner.message_text

    dialog.base_url_edit.setText("https://core.example.invalid/api")
    dialog.token_edit.setText("wtd1.good")
    dialog.test_connection_button.click()
    assert seen[-1] == ("https://core.example.invalid/api", "wtd1.good")
    assert all(tok in banner.message_text for tok in ("0.32.0", "abcdef123456", "4321"))

    dialog.later_button.click()
    assert dialog.result() == QDialog.DialogCode.Rejected


def test_pairing_wizard_saves_endpoint_and_keyring_token_from_all_entry_points(qapp, tmp_path, monkeypatch) -> None:
    vault = _fake_vault(monkeypatch)
    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)

    calls = 0

    def accept_pairing(dialog):
        nonlocal calls
        calls += 1
        dialog.select_mode("remote")
        dialog.base_url_edit.setText("http://localhost:8788")
        dialog.token_edit.setText("wtd1.local.secret")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(main_window_module.FirstRunDialog, "exec", accept_pairing)

    window = MainWindow(ClientConfig(mode="remote"))
    try:
        window.show_page(main_window_module.PAGE_TERMS)
        assert window.setup_card.isVisibleTo(window) is True

        assert window.ensure_credential() is True
        assert window.config.base_url == "http://localhost:8788"
        assert window.api_client.is_configured is True
        assert vault == {(credentials.SERVICE_NAME, "device-token@http://localhost:8788"): "wtd1.local.secret"}
        saved_json = json.loads(config_module.config_path(tmp_path).read_text(encoding="utf-8"))
        assert saved_json["base_url"] == "http://localhost:8788"
        assert "wtd1.local.secret" not in json.dumps(saved_json)
        assert window.setup_card.isVisibleTo(window) is False

        window.connect_action.trigger()
        assert calls == 2

        _apply_via_settings(window, monkeypatch, ClientConfig(base_url="https://other.example.invalid"))
        assert window.endpoint_button.text() == strings.WORKBENCH_ENDPOINT_NEEDS_TOKEN
        window.endpoint_button.click()
        assert calls == 3

        real_settings = SettingsDialog(window.config)
        emitted: list[bool] = []
        real_settings.pairingRequested.connect(lambda: emitted.append(True))
        real_settings.pairing_button.click()
        assert emitted == [True] and real_settings.result() == QDialog.DialogCode.Rejected
    finally:
        window.close()
