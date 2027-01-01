"""Real-Qt smoke test: constructs each widget under the offscreen platform
and checks core UI wiring, dialogs, shortcuts and window bounds."""

from __future__ import annotations

import asyncio

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6 import QtWidgets  # noqa: E402
from PySide6.QtGui import QAction  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QPushButton  # noqa: E402
from ui_navigation import assert_three_areas_reachable

import wuwaterm_client  # noqa: E402
from wuwaterm_client import config as config_module, strings  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
from wuwaterm_client.ui import main_window as main_window_module  # noqa: E402
from wuwaterm_client.ui.first_run_dialog import FirstRunDialog  # noqa: E402
from wuwaterm_client.ui.main_window import MainWindow  # noqa: E402
from wuwaterm_client.ui.manuscript_view import ManuscriptView  # noqa: E402
from wuwaterm_client.ui.settings_dialog import SettingsDialog  # noqa: E402
from wuwaterm_client.ui.status_view import StatusView  # noqa: E402
from wuwaterm_client.ui.terms_view import TermsView  # noqa: E402


def _dummy_client() -> ApiClient:
    async def handler(request):  # pragma: no cover - never invoked here
        raise AssertionError("no network calls expected in a construction smoke test")

    return ApiClient("https://test", _test_transport=httpx.MockTransport(handler))


def _accepting_settings(cfg: ClientConfig):
    class _AcceptedDialog:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_config(self):
            return cfg

    return _AcceptedDialog


def test_core_views_and_dialogs_construct(qapp, tmp_path, monkeypatch) -> None:
    assert TermsView(_dummy_client()).table.model().columnCount() == 5
    assert StatusView(_dummy_client()).refresh_button.isEnabled()
    assert SettingsDialog(ClientConfig()).windowTitle()
    assert FirstRunDialog().windowTitle()

    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(main_window_module, "has_token", lambda: False)
    window = MainWindow(config=ClientConfig())
    assert window.windowTitle()
    assert window.stack.currentWidget() is window.manuscript_view
    assert_three_areas_reachable(window)
    current = window.stack.currentWidget()
    window.show_page(99)
    assert window.stack.currentWidget() is current


def test_settings_push_timeouts_and_refuse_insecure_or_unwritable_changes(qapp, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(main_window_module, "has_token", lambda: True)

    captured_timeouts: list[tuple[float, float]] = []
    captured_urls: list[str] = []

    window = MainWindow(ClientConfig(base_url="http://127.0.0.1:8787", request_timeout_seconds=5.0))
    orig_timeouts = window.api_client.update_timeouts
    orig_url = window.api_client.update_base_url
    monkeypatch.setattr(
        window.api_client,
        "update_timeouts",
        lambda t, tt: (captured_timeouts.append((t, tt)), orig_timeouts(t, tt))[1],
    )
    monkeypatch.setattr(
        window.api_client,
        "update_base_url",
        lambda u: (captured_urls.append(u), orig_url(u))[1],
    )

    # 1. Valid update pushes URL and timeouts live.
    changed = ClientConfig(base_url="https://elsewhere", request_timeout_seconds=42.0, translate_timeout_seconds=99.0)
    monkeypatch.setattr(main_window_module, "SettingsDialog", _accepting_settings(changed))
    window.settings_button.click()
    assert captured_timeouts[-1] == (42.0, 99.0)
    assert captured_urls[-1] == "https://elsewhere"
    assert window.endpoint_chip.address_text == "https://elsewhere"

    # 2. Insecure address is refused on screen and changes nothing.
    saved: list[str] = []
    monkeypatch.setattr(ClientConfig, "save", lambda self, base_dir=None: saved.append(self.base_url))
    refused = ClientConfig(base_url="http://198.51.100.7:8787", request_timeout_seconds=77.0)
    monkeypatch.setattr(main_window_module, "SettingsDialog", _accepting_settings(refused))
    window.settings_button.click()
    assert window.global_banner.is_showing()
    assert window.global_banner.message_text == strings.ERROR_MSG_INSECURE_ENDPOINT
    assert window.config.base_url == "https://elsewhere"
    assert window.endpoint_chip.address_text == "https://elsewhere"
    assert captured_timeouts[-1] == (42.0, 99.0)
    assert saved == []

    # 3. Unwritable config file still applies in-session and warns in banner.
    monkeypatch.setattr(ClientConfig, "save", lambda self, base_dir=None: (_ for _ in ()).throw(OSError("read-only")))
    unwritable = ClientConfig(base_url="http://127.0.0.1:9999", request_timeout_seconds=55.0)
    monkeypatch.setattr(main_window_module, "SettingsDialog", _accepting_settings(unwritable))
    window.settings_button.click()
    assert window.global_banner.is_showing()
    assert window.global_banner.message_text == strings.SETTINGS_NOT_SAVED_MESSAGE
    assert captured_timeouts[-1] == (55.0, unwritable.translate_timeout_seconds)
    assert window.config.base_url == "http://127.0.0.1:9999"


def test_first_run_dialog_refuses_missing_token_or_address_and_refreshes_status(qapp, monkeypatch) -> None:
    dialog = FirstRunDialog(initial_mode="remote")
    assert dialog.continue_button.isEnabled() is False

    dialog.token_edit.setText("   ")
    assert dialog.continue_button.isEnabled() is False
    dialog.continue_button.click()
    assert dialog.result() != QDialog.DialogCode.Accepted and dialog.token() == ""

    dialog.continue_button.setEnabled(True)
    dialog.continue_button.click()
    assert dialog.result() != QDialog.DialogCode.Accepted

    dialog.token_edit.setText("wtd1.device.secret")
    assert dialog.continue_button.isEnabled() is True
    dialog.continue_button.click()
    assert dialog.result() != QDialog.DialogCode.Accepted and dialog.base_url_error.is_showing() is True

    dialog.base_url_edit.setText("https://core.example.invalid")
    assert dialog.base_url_error.is_showing() is False
    dialog.continue_button.click()
    assert dialog.result() == QDialog.DialogCode.Accepted

    # Accepting FirstRunDialog via MainWindow.ensure_credential stores token and refreshes StatusView.
    stored: dict[str, str] = {}
    monkeypatch.setattr(main_window_module, "has_token", lambda: bool(stored))
    monkeypatch.setattr(main_window_module, "store_token", lambda token: stored.update(token=token))
    window = MainWindow(ClientConfig(base_url="https://test"))
    refreshed: list[bool] = []
    monkeypatch.setattr(window.status_view, "refresh_credential_state", lambda: refreshed.append(True))

    class _AcceptedFirstRun:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def token(self):
            return "wtd1.device.secret"

    monkeypatch.setattr(main_window_module, "FirstRunDialog", _AcceptedFirstRun)
    assert window.ensure_credential() is True
    assert stored["token"] == "wtd1.device.secret" and refreshed == [True]


def _click_ok(dialog: SettingsDialog) -> None:
    box = dialog.findChild(QDialogButtonBox)
    assert box is not None
    box.button(QDialogButtonBox.StandardButton.Ok).click()


def test_settings_dialog_validates_syntax_and_caller_policy(qapp) -> None:
    dialog = SettingsDialog(ClientConfig(base_url="http://127.0.0.1:8787"))
    dialog.base_url_edit.setText("http://127.0.0.1:notaport")
    _click_ok(dialog)
    assert dialog.result() != QDialog.DialogCode.Accepted
    assert dialog.base_url_error.is_showing() is True
    assert dialog.base_url_error.text() == strings.SETTINGS_INVALID_BASE_URL_MESSAGE
    assert dialog.base_url_edit.property("invalid") is True

    dialog.base_url_edit.setText("http://127.0.0.1:9999")
    assert dialog.base_url_error.is_showing() is False
    assert dialog.base_url_edit.property("invalid") is False
    _click_ok(dialog)
    assert dialog.result() == QDialog.DialogCode.Accepted

    seen: list[str] = []

    def refuse(base_url: str) -> str | None:
        seen.append(base_url)
        return strings.ERROR_MSG_INSECURE_ENDPOINT

    guarded = SettingsDialog(ClientConfig(), None, refuse)
    guarded.base_url_edit.setText("  https://api.example.invalid/wuwaterm-api  ")
    _click_ok(guarded)
    assert guarded.result() != QDialog.DialogCode.Accepted
    assert guarded.base_url_error.is_showing() is True
    assert guarded.base_url_error.text() == strings.ERROR_MSG_INSECURE_ENDPOINT
    assert guarded.base_url_edit.property("invalid") is True
    assert seen == ["https://api.example.invalid/wuwaterm-api"]


def test_cancelling_translation_and_deduplicating_status_refresh(qapp) -> None:
    view = ManuscriptView(_dummy_client())
    view.source_edit.insertPlainText("Jinhsi")

    async def cancel_scenario() -> None:
        view.translate_button.click()
        view.cancel_button.click()
        await asyncio.sleep(0.01)

    asyncio.run(cancel_scenario())
    assert view.translate_button.isEnabled() and not view.cancel_button.isEnabled()
    assert view.status_label.text()

    async def refresh_scenario() -> None:
        started, release = asyncio.Event(), asyncio.Event()
        requests: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request.url.path)
            started.set()
            await release.wait()
            return httpx.Response(503)

        client = ApiClient("https://test", token_provider=lambda: "test", _test_transport=httpx.MockTransport(handler))
        status_view = StatusView(client)
        try:
            status_view.refresh_button.click()
            status_view.refresh_button.click()
            await asyncio.wait_for(started.wait(), timeout=5)
            assert not status_view.refresh_button.isEnabled()
            release.set()
            for _ in range(100):
                await asyncio.sleep(0)
                if status_view.refresh_button.isEnabled():
                    break
            assert requests == ["/v1/meta"] and status_view.refresh_button.isEnabled()
        finally:
            release.set()
            await client.aclose()

    asyncio.run(refresh_scenario())


def test_every_area_offers_token_action_and_unconfigured_buttons_enable_on_config(qapp, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(main_window_module, "has_token", lambda: True)
    window = MainWindow(config=ClientConfig(mode="remote"))
    assert callable(window.enter_token)

    # Unconfigured remote mode disables all three area submit buttons until an address is saved.
    window.manuscript_view.source_edit.insertPlainText("今汐")
    assert window.manuscript_view.translate_button.isEnabled() is False
    assert window.terms_view.search_button.isEnabled() is False
    assert window.status_view.refresh_button.isEnabled() is False

    monkeypatch.setattr(ClientConfig, "save", lambda self, base_dir=None: None)
    monkeypatch.setattr(
        main_window_module, "SettingsDialog", _accepting_settings(ClientConfig(base_url="https://example.invalid/api"))
    )
    window.settings_button.click()
    assert window.manuscript_view.translate_button.isEnabled() is True
    assert window.terms_view.search_button.isEnabled() is True
    assert window.status_view.refresh_button.isEnabled() is True

    # Spy on TokenDialog: every area's unauthorized banner button must open TokenDialog.
    dialog_opens: list[bool] = []

    class _SpyTokenDialog:
        def __init__(self, parent=None) -> None:
            pass

        def exec(self) -> int:
            dialog_opens.append(True)
            return int(QDialog.DialogCode.Rejected)

        def token(self) -> str:  # pragma: no cover
            return ""

    monkeypatch.setattr(main_window_module, "TokenDialog", _SpyTokenDialog)

    async def unauthorized_scenario() -> None:
        async def unauthorized(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"code": "unauthorized", "message": "bad token"}, "request_id": "req-401"},
            )

        client = ApiClient(
            "https://example.invalid/api",
            token_provider=lambda: "wtd1.device.secret",
            _test_transport=httpx.MockTransport(unauthorized),
        )
        window.api_client = client
        for view in (window.manuscript_view, window.terms_view, window.status_view):
            view.set_api_client(client)

        def token_buttons(container: QtWidgets.QWidget) -> list[QPushButton]:
            return [b for b in container.findChildren(QPushButton) if b.text() == strings.ACTION_ENTER_TOKEN]

        try:
            # 1) Manuscript page unauthorized error -> banner token action opens TokenDialog.
            window.manuscript_view.translate_button.click()
            for _ in range(100):
                await asyncio.sleep(0)
                if token_buttons(window.manuscript_view.llm_hint_banner):
                    break
            manuscript_buttons = token_buttons(window.manuscript_view.llm_hint_banner)
            assert manuscript_buttons
            manuscript_buttons[0].click()
            assert len(dialog_opens) == 1

            # 2) Terms page unauthorized error -> banner token action opens TokenDialog.
            window.terms_view.query_edit.setText("今汐")
            window.terms_view.search_button.click()
            for _ in range(100):
                await asyncio.sleep(0)
                if token_buttons(window.terms_view.banner):
                    break
            terms_buttons = token_buttons(window.terms_view.banner)
            assert terms_buttons
            terms_buttons[0].click()
            assert len(dialog_opens) == 2

            # 3) Status page unauthorized error -> banner token action opens TokenDialog.
            window.status_view.refresh_button.click()
            for _ in range(100):
                await asyncio.sleep(0)
                if token_buttons(window.status_view):
                    break
            status_buttons = token_buttons(window.status_view)
            assert status_buttons
            status_buttons[0].click()
            assert len(dialog_opens) == 3
        finally:
            await client.aclose()

    asyncio.run(unauthorized_scenario())


def test_ctrl_k_window_minimum_and_about_dialog(qapp, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(main_window_module, "has_token", lambda: True)
    window = MainWindow(config=ClientConfig(base_url="https://example.invalid/api"))
    window.show()

    expected = {
        0: window.manuscript_view.source_edit,
        1: window.terms_view.query_edit,
        2: window.status_view.refresh_button,
    }
    for index, widget in expected.items():
        page = window.stack.widget(index)
        assert callable(getattr(page, "focus_input", None))
        window.show_page(index)
        window.focus_current_input()
        assert page.focusWidget() is widget
    window.hide()

    screen = window.screen() or QApplication.primaryScreen()
    if screen is not None:
        workspace = screen.availableGeometry()
        minimum = window.minimumSize()
        assert minimum.width() <= workspace.width() and minimum.height() <= workspace.height()
        assert window.width() <= workspace.width() and window.height() <= workspace.height()

    captured: dict[str, str] = {}

    class _Captured(QtWidgets.QMessageBox):
        def exec(self):
            captured["text"] = self.text()
            captured["informative"] = self.informativeText()
            return QtWidgets.QMessageBox.StandardButton.Ok

    monkeypatch.setattr(main_window_module, "QMessageBox", _Captured)
    about_actions = [a for a in window.findChildren(QAction) if a.text() == strings.MENU_ABOUT]
    assert about_actions
    about_actions[0].trigger()
    assert captured["text"] == strings.ABOUT_TEXT
    assert captured["informative"] == strings.ABOUT_VERSION.format(version=wuwaterm_client.__version__)
    assert wuwaterm_client.__version__ in captured["informative"]
    window.close()
