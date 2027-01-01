"""User-visible workbench flows with isolated configuration and credentials."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import httpx
from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QDialogButtonBox

from wuwaterm_client import strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.config import APPEARANCE_DARK, ClientConfig
from wuwaterm_client.credentials import CredentialStoreUnavailable
from wuwaterm_client.ui import main_window as main_window_module, settings_dialog, status_view
from wuwaterm_client.ui.main_window import MainWindow
from wuwaterm_client.ui.settings_dialog import SettingsDialog
from wuwaterm_client.ui.terms_view import TermsView


def _lookup_terms(view: TermsView, query: str) -> None:
    async def scenario() -> None:
        view.query_edit.setText(query)
        view.search_button.click()
        for _ in range(100):
            await asyncio.sleep(0)
            if view.search_button.isEnabled() and not view.progress.is_running():
                return

    asyncio.run(scenario())


def test_local_editor_starts_when_credential_store_is_unavailable(tmp_path) -> None:
    program = '''
import sys
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
import httpx
from wuwaterm_client import app, strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.config import ClientConfig
from wuwaterm_client.ui.main_window import MainWindow

ClientConfig.load = classmethod(lambda cls, *args: cls(base_url="https://example.invalid"))
seen = []
def transport(request):
    seen.append(request.url.path)
    return httpx.Response(200, json={})
ApiClient.from_config = classmethod(lambda cls, config: cls(
    config.base_url, token_provider=lambda: "mock", _test_transport=httpx.MockTransport(transport)))
MainWindow.ensure_credential = lambda self: (_ for _ in ()).throw(AssertionError("startup asked for credentials"))

def check():
    window = next(w for w in QApplication.topLevelWidgets() if isinstance(w, MainWindow))
    assert window.isVisible()
    assert window.stack.currentWidget() is window.manuscript_view
    assert window.status_view.credential_status_value.text() == strings.SETTINGS_TOKEN_STATUS_UNKNOWN
    assert seen == []
    window.manuscript_view.source_edit.insertPlainText("local text")
    assert window.manuscript_view.source_edit.toPlainText() == "local text"
    window.manuscript_view.confirm_discard = lambda: True
    assert window.close()

def fail_callback(exc_type, exc, tb):
    sys.__excepthook__(exc_type, exc, tb)
    QApplication.exit(1)
sys.excepthook = fail_callback
original_show = MainWindow.show
def show_with_check(self):
    original_show(self)
    QTimer.singleShot(25, check)
MainWindow.show = show_with_check
raise SystemExit(app.run(["WuwaTerm"]))
'''
    environment = dict(
        os.environ,
        APPDATA=str(tmp_path),
        QT_QPA_PLATFORM="offscreen",
        PYTHON_KEYRING_BACKEND="keyring.backends.fail.Keyring",
        PYTHONPATH=f"{Path(__file__).resolve().parents[1] / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
    )
    completed = subprocess.run([sys.executable, "-c", program], env=environment, cwd=tmp_path,
                               capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr


def test_unconfigured_appearance_save_does_not_change_endpoint(qapp, monkeypatch, preserve_theme) -> None:
    dialog = SettingsDialog(ClientConfig(mode="remote"), validator=lambda _value: "unexpected")
    dialog.theme_dark_radio.setChecked(True)
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    new_config = dialog.result_config()
    assert new_config.base_url is None and new_config.appearance == APPEARANCE_DARK

    window = MainWindow(ClientConfig(mode="remote"))
    calls = []
    monkeypatch.setattr(window.api_client, "update_base_url", lambda value: calls.append(value))
    monkeypatch.setattr(ClientConfig, "save", lambda self: None)

    class _Accepted:
        def __init__(self, *args, **kwargs):
            pass

        def exec(self):
            return QDialog.DialogCode.Accepted

        def result_config(self):
            return new_config

    monkeypatch.setattr(main_window_module, "SettingsDialog", _Accepted)
    window.settings_button.click()
    assert calls == []
    assert window.config.appearance == APPEARANCE_DARK
    assert not window.api_client.is_configured


def test_unreadable_credential_state_is_unknown(qapp, monkeypatch) -> None:
    def unavailable():
        raise CredentialStoreUnavailable("unavailable")

    for mod in (status_view, settings_dialog):
        monkeypatch.setattr(mod, "read_token", unavailable)
        monkeypatch.setattr(mod, "active_backend_name", unavailable)
    window = MainWindow(ClientConfig(mode="remote"))
    dialog = SettingsDialog(ClientConfig(mode="remote"))
    assert window.status_view.credential_status_value.text() == strings.SETTINGS_TOKEN_STATUS_UNKNOWN
    assert dialog.credential_status_label.text() == strings.SETTINGS_TOKEN_STATUS_UNKNOWN
    assert window.status_view.keyring_backend_value.text() == strings.STATUS_UNKNOWN_VALUE
    assert dialog.backend_label.text() == strings.STATUS_UNKNOWN_VALUE


def test_term_selection_filter_copy_repeated_lookup_and_translation_bridge(qapp, tmp_path, monkeypatch) -> None:
    responses = [
        httpx.Response(200, json={
            "query": "Rover", "request_id": "r1",
            "matches": [
                {"zh": "漂泊者", "en": "Rover", "category": "character", "score": 1.0, "reason": "exact"},
                {"zh": "今州", "en": "Jinzhou", "category": "location", "score": 0.75, "reason": "fuzzy"},
            ],
        }),
        httpx.Response(200, json={
            "query": "Jinzhou", "request_id": "r2",
            "matches": [{"zh": "今州", "en": "Jinzhou", "category": "location", "score": 100.0, "reason": "exact"}],
        }),
        httpx.Response(200, json={"query": "missing", "request_id": "r3", "matches": []}),
    ]
    client = ApiClient(
        "https://test.invalid",
        token_provider=lambda: "example",
        _test_transport=httpx.MockTransport(lambda _req: responses.pop(0)),
    )
    view = TermsView(client)
    _lookup_terms(view, "Rover")
    assert (view.detail_zh.text(), view.detail_en.text(), view.detail_score.text()) == ("漂泊者", "Rover", "1.00")
    view.category_filter.setCurrentIndex(view.category_filter.findData("location"))
    model = view.table.model()
    assert model.rowCount() == 1 and model.index(0, 1).data() == "Jinzhou"
    assert view.detail_en.text() == "Jinzhou" and view.detail_score.text() == "0.75"
    view.copy_zh_button.click()
    assert qapp.clipboard().text() == "今州"

    # Repeated lookup refreshes selected details and copies; empty clears and disables copy buttons.
    view.category_filter.setCurrentIndex(0)
    _lookup_terms(view, "Jinzhou")
    assert view.table.model().index(0, 1).data() == "Jinzhou"
    assert (view.detail_en.text(), view.detail_zh.text()) == ("Jinzhou", "今州")
    view.copy_en_button.click()
    assert qapp.clipboard().text() == "Jinzhou"
    view.copy_zh_button.click()
    assert qapp.clipboard().text() == "今州"
    _lookup_terms(view, "missing")
    assert view.detail_en.text() == view.detail_zh.text() == ""
    assert not view.copy_en_button.isEnabled() and not view.copy_zh_button.isEnabled()

    # Manuscript <-> Terms bridge.
    window = MainWindow(ClientConfig())
    window.manuscript_view.lookup_requested.emit("Rover")
    assert window.stack.currentWidget() is window.terms_view
    assert window.terms_view.query_edit.text() == "Rover"
    assert not window.terms_view.progress.is_running()
    window.terms_view.translate_requested.emit("Rover")
    work = window.manuscript_view
    assert window.stack.currentWidget() is work
    assert work.source_edit.raw_text() == "Rover"
    assert work.translate_button.isEnabled()
    work.target_edit.insertPlainText("漂泊者")
    with monkeypatch.context() as patched:
        patched.setattr(work, "confirm_discard", lambda: False)
        window.terms_view.translate_requested.emit("Jinhsi")
    assert (work.source_edit.raw_text(), work.target_edit.raw_text()) == ("Rover", "漂泊者")
    assert work.document_dirty
    monkeypatch.setattr(work, "confirm_discard", lambda: True)
    window.close()


def test_global_save_shortcut_respects_active_input_method_and_switches_from_lookup(qapp, tmp_path) -> None:
    from wuwaterm_client import manuscript

    window = MainWindow(ClientConfig())
    view = window.manuscript_view
    path = tmp_path / "draft.json"
    manuscript.save_workfile(path, manuscript.empty_workfile())
    assert view.open_path(path)
    window.show()
    view.source_edit.setFocus()
    qapp.processEvents()
    before = path.read_bytes()
    QCoreApplication.sendEvent(view.source_edit, QInputMethodEvent("ni", []))
    QTest.keyClick(view.source_edit, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    qapp.processEvents()
    assert path.read_bytes() == before
    assert view.composing
    assert strings.MANUSCRIPT_FINISH_INPUT in view.status_label.text()
    QCoreApplication.sendEvent(view.source_edit, QInputMethodEvent())
    view.source_edit.insertPlainText("draft text")
    assert view.document_dirty

    window.show_page(main_window_module.PAGE_TERMS)
    window.terms_view.query_edit.setFocus()
    qapp.processEvents()
    QTest.keyClick(window.terms_view.query_edit, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    qapp.processEvents()
    assert window.stack.currentWidget() is view
    assert path.read_bytes() != before and not view.document_dirty
    window.close()


def test_settings_categories_small_layout_and_modal_lifecycle(qapp, monkeypatch, preserve_theme) -> None:
    previews: list[str] = []
    with monkeypatch.context() as patched:
        patched.setattr(settings_dialog.theme, "current_preference", lambda: "system")
        untouched = SettingsDialog(ClientConfig(appearance="light"))
        patched.setattr(settings_dialog.theme, "apply_theme", lambda _app, value: previews.append(value))
        untouched.reject()
        assert previews == []

        dialog = SettingsDialog(ClientConfig(base_url="https://example.invalid", appearance="light"))
        dialog.resize(760, 560)
        dialog.show()
        qapp.processEvents()
        assert dialog.category_sidebar.isVisibleTo(dialog)
        dialog.category_buttons[1].click()
        assert dialog.base_url_edit.isVisibleTo(dialog)
        dialog.base_url_edit.setText("http://example.invalid")
        dialog.category_buttons[2].click()
        assert dialog.enter_token_button.isVisibleTo(dialog)
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()
        assert dialog.category_stack.currentIndex() == 1
        assert dialog.base_url_error.is_showing() and dialog.base_url_edit.isVisibleTo(dialog)
        dialog.category_buttons[0].click()
        dialog.theme_dark_radio.setChecked(True)
        dialog.reject()
    assert previews == ["dark", "system"]

    # Compact layout switches to combo box and keeps buttons reachable.
    settings_dialog.theme.apply_theme(qapp, "light")
    small = SettingsDialog(ClientConfig())
    small.setMinimumSize(0, 0)
    small.resize(500, 350)
    small.show()
    qapp.processEvents()
    assert small.size().width() <= 500 and small.size().height() <= 350
    assert small.category_combo.isVisibleTo(small) and small.category_combo.findData(2) == -1
    small.category_combo.setCurrentIndex(1)
    assert small.mode_remote_radio.isHidden() and small.connection_card.isHidden()
    small.advanced_remote.click()
    assert small.mode_remote_radio.isChecked() and small.connection_card.isVisibleTo(small)
    small.category_combo.setCurrentIndex(2)
    assert small.enter_token_button.isVisibleTo(small)
    assert small.scroll_area.verticalScrollBar().maximum() >= 0
    assert small.findChild(QDialogButtonBox).geometry().bottom() < small.height()
    small.reject()

    # Modal dialogs are released after each session and diagnostics opens status view.
    window = MainWindow(ClientConfig(mode="remote"))
    try:
        for _ in range(3):
            QTimer.singleShot(0, lambda: qapp.activeModalWidget().reject())
            window.settings_button.click()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            assert not window.findChildren(SettingsDialog)

        def open_diagnostics() -> None:
            active = qapp.activeModalWidget()
            assert isinstance(active, SettingsDialog)
            active.category_buttons[1].click()
            active.diagnostics_button.click()

        QTimer.singleShot(0, open_diagnostics)
        window.settings_button.click()
        assert window.stack.currentWidget() is window.status_view

        captured_errors: list[BaseException] = []
        monkeypatch.setattr(sys, "excepthook", lambda _t, exc, _tb: captured_errors.append(exc))
        monkeypatch.setattr(SettingsDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
        monkeypatch.setattr(
            SettingsDialog, "result_config", lambda self: (_ for _ in ()).throw(RuntimeError("cannot read settings"))
        )
        window.settings_button.click()
        assert any(isinstance(e, RuntimeError) and "cannot read settings" in str(e) for e in captured_errors)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not window.findChildren(SettingsDialog)
    finally:
        window.close()
