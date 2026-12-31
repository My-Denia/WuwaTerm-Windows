"""Managed Core onboarding, dictionary recovery, credentials and mode switching."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import document_stream as ds
import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QDialog, QLineEdit  # noqa: E402

from wuwaterm_client import credentials, managed_client, strings  # noqa: E402
from wuwaterm_client.api import ApiClient, MetaResult, TermMatch, TermsResult  # noqa: E402
from wuwaterm_client.config import (  # noqa: E402
    MODE_DIRECT,
    MODE_REMOTE,
    ClientConfig,
    config_path,
)
from wuwaterm_client.errors import (  # noqa: E402
    ERROR_CORE_DISCONNECTED,
    ERROR_CORE_START_FAILED,
    ClientError,
)
from wuwaterm_client.managed_client import ManagedClient, ManagedDictionary
from wuwaterm_client.core_manager import CoreDataStatus, CoreManagerError
from wuwaterm_client.services.dictionary_bootstrap import (  # noqa: E402
    STATE_ERROR,
    STATE_READY,
    DictionarySnapshot,
)
from wuwaterm_client.ui import main_window as main_window_module  # noqa: E402
from wuwaterm_client.ui.first_run_dialog import (  # noqa: E402
    FirstRunDialog,
    LlmTestOutcome,
    describe_dictionary_snapshot,
)
from wuwaterm_client.ui.main_window import MainWindow  # noqa: E402
from wuwaterm_client.ui.settings_dialog import SettingsDialog  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture()
def memory_vault(managed_core, monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    vault: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(
        credentials.keyring,
        "set_password",
        lambda s, u, p: vault.__setitem__((s, u), p),
    )
    monkeypatch.setattr(
        credentials.keyring,
        "get_password",
        lambda s, u: vault.get((s, u)),
    )
    monkeypatch.setattr(
        credentials.keyring,
        "delete_password",
        lambda s, u: vault.pop((s, u), None),
    )
    return vault


@pytest.fixture
def managed_core(monkeypatch):
    """Keep the real managed client and replace only its process boundary."""
    manager = Mock(
        running=True,
        handshake=SimpleNamespace(core_version="0.37.0"),
        data_status=CoreDataStatus("unready", None, False, False, False),
        client=Mock(spec=ApiClient),
        stop=AsyncMock(),
        update_llm_config=AsyncMock(return_value={"configured": False}),
        request_dictionary_update=AsyncMock(),
        import_dictionary=AsyncMock(return_value=_READY),
    )

    async def settle(*, on_status):
        manager.data_status = _READY
        on_status(_READY)

    manager.wait_until_data_settles = settle
    monkeypatch.setattr("wuwaterm_client.managed_client.CoreManager", lambda **kw: manager)
    return manager


_READY = CoreDataStatus(STATE_READY, "b" * 64, True, True, False)


def _make_bootstrap(tmp_path: Path) -> ManagedDictionary:
    feed = ManagedDictionary(data_dir=tmp_path / "data")
    ManagedClient(ClientConfig(), feed)
    return feed


def test_first_run_dialog_defaults_to_direct_validates_and_bootstraps(
    qapp, tmp_path: Path, memory_vault
) -> None:
    bootstrap = _make_bootstrap(tmp_path)
    tested: list[tuple[str, str, str]] = []

    async def fake_llm_tester(url: str, model: str, key: str) -> LlmTestOutcome:
        tested.append((url, model, key))
        return LlmTestOutcome(
            ok=True,
            message=strings.FIRST_RUN_DIRECT_TEST_SUCCESS.format(model=model),
        )

    dialog = FirstRunDialog(
        llm_connection_tester=fake_llm_tester,
        dictionary_bootstrap=bootstrap,
    )
    assert dialog.selected_mode() == MODE_DIRECT
    assert dialog.llm_api_key_edit.echoMode() == QLineEdit.EchoMode.Password
    assert dialog.llm_base_url() == "https://api.deepseek.com/v1"
    assert dialog.llm_model() == "deepseek-chat"
    assert dialog.continue_button.isEnabled() is False

    assert dialog.local_only_button.isDefault()
    assert not dialog.llm_api_key_edit.isVisibleTo(dialog)
    dialog.model_toggle.click()
    assert dialog.llm_api_key_edit.isVisibleTo(dialog)
    # Switching preset fills OpenAI defaults cleanly.
    dialog.llm_provider_combo.setCurrentIndex(dialog.llm_provider_combo.findData("openai"))
    assert dialog.llm_base_url() == "https://api.openai.com/v1"
    assert dialog.llm_model() == "gpt-4o-mini"
    assert dialog.llm_provider_preset() == "openai"

    # Non-loopback plain HTTP is refused on the URL field before probing.
    dialog.llm_base_url_edit.setText("http://198.51.100.7:8080/v1")
    dialog.llm_api_key_edit.setText("sk-test-secret")
    assert dialog.continue_button.isEnabled() is True
    dialog.test_connection_button.click()
    assert dialog.llm_base_url_error.is_showing() is True
    assert tested == []

    # Valid HTTPS endpoint passes probe and triggers ManagedDictionary.
    # Changing to a different origin cleared the pending key first (anti-leakage).
    dialog.llm_base_url_edit.setText("https://api.openai.com/v1")
    assert dialog.llm_api_key() == ""
    dialog.llm_api_key_edit.setText("sk-test-secret")
    dialog.test_connection_button.click()
    assert tested == [("https://api.openai.com/v1", "gpt-4o-mini", "sk-test-secret")]
    assert bootstrap.snapshot().state == STATE_READY
    assert bootstrap.snapshot().terms_ready is True
    assert dialog.dictionary_status_label.text() == strings.DICTIONARY_STATE_READY
    dialog.close()


def test_cancelling_one_waiter_keeps_shared_update_alive(tmp_path, managed_core):
    feed = _make_bootstrap(tmp_path)

    async def exercise():
        release = asyncio.Event()

        async def settle(*, on_status):
            await release.wait()
            on_status(_READY)

        managed_core.wait_until_data_settles = settle
        first = asyncio.create_task(feed.update())
        second = asyncio.create_task(feed.update())
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert not feed.owner.cancel_requested
        release.set()
        assert (await second).terms_ready
        managed_core.request_dictionary_update.assert_awaited_once()

        # Once the last waiter leaves, the next active status must cancel
        # the child download and drain its terminal status before retrying.
        started = asyncio.Event()
        release.clear()
        managed_core.cancel_dictionary_update = AsyncMock()

        async def cancelling(*, on_status):
            if managed_core.cancel_dictionary_update.await_count:
                on_status(CoreDataStatus("cancelled", None, False, False, False))
                return
            started.set()
            await release.wait()
            on_status(CoreDataStatus("downloading", None, False, False, True))

        managed_core.wait_until_data_settles = cancelling
        last = asyncio.create_task(feed.update(force=True))
        await asyncio.wait_for(started.wait(), timeout=2)
        update = feed.owner.update_task
        last.cancel()
        with pytest.raises(asyncio.CancelledError):
            await last
        release.set()
        await asyncio.wait_for(update, timeout=2)
        managed_core.cancel_dictionary_update.assert_awaited_once()
        assert feed.snapshot().state == "cancelled"
        managed_core.wait_until_data_settles = settle
        assert (await feed.update()).state == STATE_READY

    asyncio.run(exercise())


def test_direct_onboarding_stores_key_in_isolated_slot_not_config_json(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_vault
) -> None:
    from wuwaterm_client import config as config_module

    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    bootstrap = _make_bootstrap(tmp_path)
    asyncio.run(bootstrap.update())

    class _DirectWizardStub:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def exec(self) -> int:
            return int(QDialog.DialogCode.Accepted)

        def selected_mode(self) -> str:
            return MODE_DIRECT

        def llm_provider_preset(self) -> str:
            return "deepseek"

        def llm_base_url(self) -> str:
            return "https://api.deepseek.com/v1"

        def llm_model(self) -> str:
            return "deepseek-chat"

        def llm_api_key(self) -> str:
            return "sk-direct-isolated-secret"

        def uses_existing_llm_api_key(self) -> bool:
            return False

    monkeypatch.setattr(main_window_module, "FirstRunDialog", _DirectWizardStub)

    window = MainWindow(ClientConfig(mode=MODE_DIRECT), dictionary_bootstrap=bootstrap)
    try:
        assert isinstance(window.api_client, ManagedClient)
        assert window.open_connection_setup() is True
        assert window.config.mode == MODE_DIRECT
        assert window.config.llm_base_url == "https://api.deepseek.com/v1"
        assert window.config.llm_model == "deepseek-chat"
        assert window.config.is_configured is True
        assert memory_vault == {
            (credentials.SERVICE_NAME, "llm-api-key@https://api.deepseek.com"): "sk-direct-isolated-secret"
        }
        saved_text = config_path(tmp_path).read_text(encoding="utf-8")
        assert "sk-direct-isolated-secret" not in saved_text
        assert window.mode_switch_button.text() == strings.WORKBENCH_MODE_DIRECT
    finally:
        window.close()


def test_settings_dialog_edits_direct_llm_and_imports_terms_db_readonly(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_vault
) -> None:
    bootstrap = _make_bootstrap(tmp_path)
    revision = "b" * 64
    monkeypatch.setattr(
        ManagedDictionary, "read_term_count",
        staticmethod(lambda _path: 128),
    )
    external = tmp_path / "external" / "terms.db"
    external.parent.mkdir(parents=True)
    external.write_bytes(b"original-readonly-db")

    dialog = SettingsDialog(
        ClientConfig(mode=MODE_DIRECT),
        dictionary_bootstrap=bootstrap,
    )
    changed_keys: list[str] = []
    dict_signals: list[bool] = []
    dialog.llmCredentialChanged.connect(changed_keys.append)
    dialog.dictionaryChanged.connect(lambda: dict_signals.append(True))

    # Import external terms.db without modifying the source file.
    async def import_and_count():
        dialog.import_dictionary_file(external)
        await dialog._dict_task
        await dialog._term_count_task

    asyncio.run(import_and_count())
    assert dict_signals == [True]
    assert external.read_bytes() == b"original-readonly-db"
    assert bootstrap.snapshot().revision == revision
    assert dialog.dictionary_revision_value.text() == revision[:16]
    assert dialog.dictionary_term_count_value.text() == "128"

    # Accepting unrelated preferences must not opt into a model. Entering
    # just the key for a fresh preset supplies both displayed defaults.
    assert dialog.result_config().llm_base_url is None
    assert dialog.result_config().llm_model is None
    assert dialog.llm_base_url_edit.isHidden()
    dialog.llm_api_key_edit.setText("sk-settings-key")
    dialog._on_accepted()

    assert dialog.result() == QDialog.DialogCode.Accepted
    assert changed_keys == ["https://api.deepseek.com"]
    assert memory_vault[(credentials.SERVICE_NAME, "llm-api-key@https://api.deepseek.com")] == "sk-settings-key"
    result = dialog.result_config()
    assert result.mode == MODE_DIRECT
    assert result.llm_base_url == "https://api.deepseek.com/v1"
    assert result.llm_model == "deepseek-chat"
    assert result.is_configured is True


def test_browsing_presets_reads_selected_key_without_activating_a_model(qapp, memory_vault):
    credentials.store_llm_api_key("fixture", origin="https://api.openai.com")
    dialog = SettingsDialog(ClientConfig())
    try:
        assert not dialog.forget_llm_key_button.isEnabled()
        dialog.llm_provider_combo.setCurrentIndex(dialog.llm_provider_combo.findData("openai"))
        assert dialog.llm_key_status_label.text() == strings.SETTINGS_DIRECT_LLM_KEY_STATUS_STORED
        assert dialog.forget_llm_key_button.isEnabled()
        dialog.llm_api_key_edit.setText("discarded")
        dialog.llm_api_key_edit.clear()
        dialog._on_accepted()
        result = dialog.result_config()
        assert result.llm_base_url is None and result.llm_model is None
        assert result.llm_provider_preset == ClientConfig().llm_provider_preset
        assert credentials.read_llm_api_key(origin="https://api.openai.com") == "fixture"
    finally:
        dialog.close()


@pytest.mark.parametrize("provider,model", [("deepseek", "deepseek-chat"), ("custom", "local-model")])
def test_model_endpoint_override_uses_only_the_selected_provider_defaults(qapp, memory_vault, provider, model):
    dialog = SettingsDialog(ClientConfig())
    try:
        dialog.llm_provider_combo.setCurrentIndex(dialog.llm_provider_combo.findData(provider))
        if provider == "deepseek":
            dialog.address_toggle.click()
        dialog.llm_base_url_edit.setText("https://relay.example.invalid/v1")
        dialog.llm_api_key_edit.setText("fixture")
        dialog._on_accepted()
        if provider == "custom":
            assert dialog.llm_model_error.is_showing() and not memory_vault
            dialog.llm_model_edit.setText(model)
            dialog._on_accepted()
        assert dialog.result() == QDialog.DialogCode.Accepted
        result = dialog.result_config()
        assert result.llm_model == model and result.llm_base_url == "https://relay.example.invalid/v1"
        assert credentials.read_llm_api_key(origin=result.llm_base_url) == "fixture"
    finally:
        dialog.close()


def test_hot_switch_between_direct_and_remote_closes_old_client_and_clears_all_four_views(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_vault
) -> None:
    from wuwaterm_client import config as config_module

    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    bootstrap = _make_bootstrap(tmp_path)
    asyncio.run(bootstrap.update())
    credentials.store_token("wtd1.remote.secret", origin="https://core.example.invalid")
    credentials.store_llm_api_key("sk-direct-secret", origin="https://api.deepseek.com")

    class _PendingTask:
        def __init__(self) -> None:
            self.cancelled = False

        def done(self) -> bool:
            return False

        def cancel(self) -> None:
            self.cancelled = True

    async def scenario() -> None:
        initial = ClientConfig(
            mode=MODE_REMOTE,
            base_url="https://core.example.invalid",
            llm_base_url="https://api.deepseek.com/v1",
            llm_model="deepseek-chat",
        )
        window = MainWindow(initial, dictionary_bootstrap=bootstrap)
        try:
            assert isinstance(window.api_client, ApiClient)
            old_remote = window.api_client
            closed_clients: list[object] = []
            real_remote_aclose = old_remote.aclose

            async def track_remote_close() -> None:
                closed_clients.append(old_remote)
                await real_remote_aclose()

            old_remote.aclose = track_remote_close  # type: ignore[method-assign]

            # Populate stale remote state and pending tasks across views.
            tasks = [_PendingTask() for _ in range(3)]
            window.translate_view._task, window.terms_view._task, window.status_view._task = tasks
            window.translate_view.result_edit.setPlainText("Remote Answer")
            window.terms_view._render_result(
                TermsResult(
                    "今汐",
                    (
                        TermMatch("今汐", "Jinhsi", "resonator", 1.0, "exact"),
                        TermMatch("今州", "Jinzhou", "location", 0.8, "fuzzy"),
                    ),
                    "req-remote",
                )
            )
            window.status_view._show_meta(
                MetaResult(
                    service_version="0.22.0",
                    api_version="v1",
                    schema_version="1",
                    source_profile="full",
                    source_commit="1" * 40,
                    term_count=999,
                    llm_configured=True,
                    request_id="req-remote-1",
                )
            )
            window.manuscript_view.set_capabilities(frozenset({"semantic-review-v1"}))
            assert window._meta is not None

            # Hot-switch remote -> direct via status-bar switch_mode().
            assert window.switch_mode(MODE_DIRECT) is True
            await window.drain_closing_clients()

            assert [t.cancelled for t in tasks] == [True, True, True]
            assert closed_clients == [old_remote]
            assert isinstance(window.api_client, ManagedClient)
            new_local = window.api_client
            assert window.translate_view._api_client is new_local
            assert window.translate_view.knowledge_panel._api_client is new_local
            assert window.terms_view._api_client is new_local
            assert window.terms_view.knowledge_panel._api_client is new_local
            assert window.status_view._api_client is new_local
            assert window.manuscript_view._api_client is new_local
            assert window.manuscript_view.knowledge_panel._api_client is new_local
            assert window.translate_view.result_edit.toPlainText() == ""
            assert window.terms_view.table.model().rowCount() == 0
            assert window.status_view.service_version_value.text() == strings.STATUS_UNKNOWN_VALUE
            assert window._meta is None
            assert window.mode_switch_button.text() == strings.WORKBENCH_MODE_DIRECT
            assert window.status_view._credential_card.isHidden()
            assert window.manuscript_view.status_label.text() != strings.MANUSCRIPT_ENDPOINT_CHANGED

            # Saving updated direct LLM settings invalidates ManagedClient runtime.
            invalidated: list[ClientConfig] = []
            real_invalidate = new_local.invalidate_runtime

            def spy_invalidate(cfg=None):
                invalidated.append(cfg)
                return real_invalidate(cfg)

            new_local.invalidate_runtime = spy_invalidate  # type: ignore[method-assign]
            window._apply_settings(
                ClientConfig(
                    mode=MODE_DIRECT,
                    base_url="https://core.example.invalid",
                    llm_base_url="https://api.openai.com/v1",
                    llm_model="gpt-4o-mini",
                    llm_provider_preset="openai",
                )
            )
            assert len(invalidated) == 1
            assert invalidated[0].llm_model == "gpt-4o-mini"

            # Hot-switch direct -> remote closes the ManagedClient cleanly.
            real_local_aclose = new_local.aclose

            async def track_local_close() -> None:
                closed_clients.append(new_local)
                await real_local_aclose()

            new_local.aclose = track_local_close  # type: ignore[method-assign]
            assert window.switch_mode(MODE_REMOTE) is True
            await window.drain_closing_clients()

            assert closed_clients == [old_remote, new_local]
            assert isinstance(window.api_client, ApiClient)
            assert window.mode_switch_button.text() == strings.WORKBENCH_MODE_REMOTE
            assert window.endpoint_button.text() == strings.WORKBENCH_ENDPOINT_CONFIGURED
        finally:
            window.close()
            await window.drain_closing_clients()

    asyncio.run(scenario())


def test_dictionary_guidance_only_attributes_explicit_network_errors_to_connectivity() -> None:
    generic = "DataSourceError: local data operation failed"
    snapshot = DictionarySnapshot(state=STATE_ERROR, error=generic, terms_db=Path("terms.db"))
    assert describe_dictionary_snapshot(snapshot) == strings.DICTIONARY_STATE_ERROR_KEEPING_ACTIVE.format(
        error=strings.DICTIONARY_SOURCE_RETRY
    )
    assert "网络" not in describe_dictionary_snapshot(snapshot)
    first_run = describe_dictionary_snapshot(DictionarySnapshot(state=STATE_ERROR, error=generic))
    assert "重试" in first_run and "网络" not in first_run and "当前词库" not in first_run
    for label in ("download timed out", "could not connect to the download server", "download failed with HTTP 503"):
        message = describe_dictionary_snapshot(
            DictionarySnapshot(state=STATE_ERROR, error=f"DataSourceError: {label} (README.md)")
        )
        assert "网络" in message
    validation = DictionarySnapshot(state=STATE_ERROR, error="DataSourceError: downloaded data failed validation")
    assert "网络" not in describe_dictionary_snapshot(validation)
    for detail in ("another instance is writing the local data directory", "another local data write is in progress"):
        message = describe_dictionary_snapshot(DictionarySnapshot(state=STATE_ERROR, error=detail))
        assert message == strings.DICTIONARY_PEER_PREPARING and detail not in message
    unknown = DictionarySnapshot(state=STATE_ERROR, error="write failed (文件夹)")
    assert describe_dictionary_snapshot(unknown) == first_run
    assert "磁盘空间" in first_run and "文件夹权限" in first_run
    local = DictionarySnapshot(state=STATE_ERROR, error=strings.ERROR_MSG_UNSUPPORTED_CORE)
    assert strings.ERROR_MSG_UNSUPPORTED_CORE in describe_dictionary_snapshot(local)


def test_cancelled_update_keeps_the_active_dictionary_status(qapp, tmp_path, memory_vault):
    from dataclasses import replace

    feed = _make_bootstrap(tmp_path)
    feed.publish(_READY)
    dialog = SettingsDialog(ClientConfig(), dictionary_bootstrap=feed)
    try:
        before = dialog.dictionary_status_value.text()
        feed.publish(replace(_READY, state="cancelled"))
        assert dialog.dictionary_status_value.text() == before
    finally:
        dialog.close()
    reopened = SettingsDialog(ClientConfig(), dictionary_bootstrap=feed)
    try:
        assert reopened.dictionary_status_value.text() == before
        feed.publish(replace(_READY, state="cancelled", knowledge_ready=False))
        assert reopened.dictionary_status_value.text() == strings.DICTIONARY_STATE_READY_TERMS_ONLY
    finally:
        reopened.close()


def test_dictionary_feedback_visible_next_to_actions(qapp, tmp_path, managed_core, memory_vault, preserve_theme, monkeypatch):
    from dataclasses import replace
    from PySide6.QtWidgets import QFileDialog
    from wuwaterm_client import theme
    from wuwaterm_client.core_manager import CoreManagerError

    theme.apply_theme(qapp, "light")
    feed = _make_bootstrap(tmp_path)
    dialog = SettingsDialog(ClientConfig(), dictionary_bootstrap=feed)
    try:
        dialog._select_category(3)
        dialog.show()
        qapp.processEvents()
        dialog.resize(600, 420)
        qapp.processEvents()
        viewport = dialog.scroll_area.viewport()
        banner = dialog.dictionary_banner
        managed_core.import_dictionary.side_effect = CoreManagerError("invalid")
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(tmp_path / "invalid.db"), ""))
        dialog.import_dictionary_button.setFocus()
        dialog.import_dictionary_button.click()
        qapp.processEvents()
        assert banner.isVisible() and viewport.rect().contains(banner.mapTo(viewport, banner.rect().bottomLeft()))
        feed.publish(replace(_READY, state="cancelled"))
        qapp.processEvents()
        assert banner.message_text == strings.DICTIONARY_STATE_CANCELLED
        assert viewport.rect().contains(banner.mapTo(viewport, banner.rect().bottomLeft()))
        assert dialog.scroll_area.verticalScrollBar().value() == 0
    finally:
        dialog.close()


def test_failed_import_after_settings_disposal_remains_visible(
    qapp, tmp_path, managed_core, memory_vault
):
    from PySide6.QtCore import QEvent

    from wuwaterm_client.core_manager import CoreManagerError

    feed = ManagedDictionary(data_dir=tmp_path)
    window = MainWindow(ClientConfig(), dictionary_bootstrap=feed)
    feed.publish(_READY)

    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()

        async def reject(*args, **kwargs):
            started.set()
            await release.wait()
            raise CoreManagerError("invalid")

        managed_core.import_dictionary.side_effect = reject
        dialog = window._new_settings_dialog()
        dialog.import_dictionary_file(tmp_path / "terms.db")
        task = dialog._dict_task
        await asyncio.wait_for(started.wait(), timeout=2)
        dialog.reject()
        dialog.dispose()
        qapp.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        release.set()
        await task

    try:
        asyncio.run(exercise())
        assert feed.snapshot().state == STATE_ERROR
        assert window.terms_view.search_button.isEnabled()
        assert window._dictionary_facts()[0] == strings.STATUS_BAR_LOCAL_DICT_READY
        reopened = window._new_settings_dialog()
        assert "导入" in reopened.dictionary_status_value.text()
        reopened.dispose()
    finally:
        window.close()


def test_knowledge_build_failure_keeps_direct_terms_usable(
    qapp, tmp_path: Path, memory_vault
) -> None:
    bootstrap = _make_bootstrap(tmp_path)
    bootstrap.publish(CoreDataStatus(STATE_ERROR, "active", True, False, False))
    assert bootstrap.snapshot().terms_ready
    assert not bootstrap.snapshot().knowledge_ready

    window = MainWindow(ClientConfig(mode=MODE_DIRECT), dictionary_bootstrap=bootstrap)
    try:
        assert isinstance(window.api_client, ManagedClient)
        assert window.api_client.is_configured is True
        assert window.terms_view.search_button.isEnabled() is True
        assert window.endpoint_button.text() == strings.DIRECT_MODEL_APPLYING
    finally:
        window.close()


def test_busy_dictionary_keeps_retry_visible_and_adopts_only_complete_peer_update(
    qapp, tmp_path, monkeypatch, managed_core, memory_vault, preserve_theme
):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QPushButton
    from wuwaterm_client import core_updates, theme

    theme.apply_theme(qapp, "light")

    runtime = core_updates.RuntimeChoice(None, None, "source")
    monkeypatch.setattr(core_updates, "session_runtime", lambda: runtime)
    feed = ManagedDictionary(data_dir=tmp_path)
    window = MainWindow(ClientConfig(), dictionary_bootstrap=feed)
    from dataclasses import replace

    busy = CoreDataStatus(STATE_ERROR, "old", True, True, False,
                          source_game_version="3.8.0", pinned_commit="b" * 40,
                          error="another instance is writing the local data directory")
    feed.publish(replace(busy, revision=None, terms_ready=False, knowledge_ready=False,
                         source_game_version=None, pinned_commit=None))
    window.show_page(main_window_module.PAGE_TERMS)
    assert window.terms_view.empty_card._subtitle.text() == strings.DICTIONARY_PEER_PREPARING
    assert any(button.text() == strings.ACTION_OPEN_DICTIONARY_SETTINGS
               for button in window.terms_view.empty_card.findChildren(QPushButton))
    assert window.manuscript_view._dictionary_hint()[1] == strings.ACTION_OPEN_DICTIONARY_SETTINGS
    managed_core.data_status = busy
    feed.publish(busy)
    dialog = window._new_settings_dialog()
    try:
        assert window._dictionary_facts()[0] == strings.STATUS_BAR_LOCAL_DICT_READY
        dialog._select_category(3)
        dialog.show()
        qapp.processEvents()
        dialog.resize(600, 420)
        for index in (3, 0, 1, 2, 3):
            dialog._select_category(index)
            qapp.processEvents()
            area = dialog.scroll_area
            assert area.horizontalScrollBar().maximum() == 0, (
                index, area.viewport().width(), area.widget().minimumSizeHint().width()
            )
            scroll = dialog.scroll_area.verticalScrollBar()
            assert scroll.value() == 0
            if index in (0, 2):
                assert scroll.maximum() == 0
            elif index == 3:
                scroll.setValue(scroll.maximum())
        scroll.setValue(0)
        viewport = dialog.scroll_area.viewport()
        button = dialog.update_dictionary_button
        assert button.isVisible() and button.isEnabled()
        assert viewport.rect().contains(button.mapTo(viewport, QPoint(0, button.height() - 1)))
        first = button.mapTo(viewport, QPoint())
        imported = dialog.import_dictionary_button.mapTo(viewport, QPoint())
        if imported.y() >= first.y() + button.height():
            assert imported.x() == first.x()
        assert strings.DICTIONARY_BUSY_RETRY in dialog.dictionary_status_value.text()

        # Disabling a focused action must not tab into the mirror field
        # and scroll the retry controls out of the viewport.
        from PySide6.QtWidgets import QFileDialog
        from wuwaterm_client.services.dictionary_bootstrap import DictionaryImportError

        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: ("", ""))
        dialog.import_dictionary_button.setFocus()
        dialog.import_dictionary_button.click()
        qapp.processEvents()
        assert dialog.import_dictionary_button.hasFocus()

        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(tmp_path / "terms.db"), ""))
        monkeypatch.setattr(feed, "import_terms_db", AsyncMock(side_effect=DictionaryImportError("invalid")))
        dialog.import_dictionary_button.setFocus()
        qapp.processEvents()
        scroll.setValue(0)
        dialog.import_dictionary_button.click()
        qapp.processEvents()
        feed.import_terms_db.assert_awaited_once()
        assert not dialog.mirror_prefix_edit.hasFocus()
        assert scroll.value() == 0

        dialog.mirror_prefix_edit.setText("http://mirror.example.invalid")
        button.click()
        qapp.processEvents()
        error = dialog.mirror_prefix_error
        assert error.isVisible() and viewport.rect().contains(error.mapTo(viewport, error.rect().bottomLeft()))
        dialog.mirror_prefix_edit.clear()

        async def resume():
            from wuwaterm.constants import get_source_profile

            import httpx

            def activate():
                qapp.applicationStateChanged.emit(Qt.ApplicationState.ApplicationActive)

            revision = tmp_path / "revisions" / "new"
            revision.mkdir(parents=True)
            (revision / "terms.db").touch()
            pointer = tmp_path / "active.json"
            published = {
                "format": 1, "revision": "new", "terms": True, "knowledge": True,
                "pinned_commit": get_source_profile().pinned_commit,
            }
            pointer.write_text(json.dumps(published), encoding="utf-8")
            activate()
            assert window._bootstrap_task is None
            (revision / "knowledge.db").touch()
            pointer.write_text(json.dumps({**published, "pinned_commit": "0" * 40}), encoding="utf-8")
            activate()
            assert window._bootstrap_task is None
            pointer.write_text(json.dumps(published), encoding="utf-8")

            started, release = asyncio.Event(), asyncio.Event()

            async def handle(request):
                if request.url.path == "/v1/meta":
                    return httpx.Response(503)
                if request.url.path == "/v1/terms":
                    return httpx.Response(200, json={"query": "漂泊者", "matches": [], "request_id": "lookup"})
                assert request.url.path == "/v1/documents/translations"
                started.set()
                await release.wait()
                return ds.answer(request, "Rover", kind="exact", request_id="translation")

            await window.api_client.start()
            previous = managed_core.client
            managed_core.client = ApiClient("https://example.invalid", token_provider=lambda: "test",
                                            _test_transport=httpx.MockTransport(handle))
            managed_core.client._capabilities = frozenset({"document-translation-v1"})
            translation = asyncio.create_task(window.api_client.translate("漂泊者"))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                activate()
                assert window._bootstrap_task is None
                assert (await window.api_client.lookup_terms("漂泊者")).request_id == "lookup"
            finally:
                release.set()
                result = await translation
                await managed_core.client.aclose()
                managed_core.client = previous
            assert result.text == "Rover"
            assert window._bootstrap_task is None
            managed_core.request_dictionary_update.assert_not_awaited()

            async def adopt(*, on_status):
                # Core continues to serve the old revision during the swap.
                on_status(replace(busy, state=STATE_READY, error=None, updating=True))
                assert window._dictionary_facts()[0] == strings.STATUS_BAR_LOCAL_DICT_READY
                assert not window.global_banner.is_showing()
                on_status(replace(_READY, revision="new", pinned_commit=published["pinned_commit"],
                                  source_game_version="4.0.0"))
                assert not window.global_banner.is_showing()

            managed_core.wait_until_data_settles = adopt
            activate()
            await window._bootstrap_task
            managed_core.request_dictionary_update.assert_awaited_once_with(
                force=False, base_url_prefix=None, protected_revisions=None
            )
            assert feed.snapshot().state == STATE_READY

        asyncio.run(resume())
    finally:
        dialog.close()
        window.close()


def test_cross_origin_url_or_provider_change_clears_pending_api_key_in_both_dialogs(
    qapp, memory_vault
) -> None:
    """Same-origin path edits preserve a typed key; cross-origin or provider switches clear it."""
    # FirstRunDialog
    first = FirstRunDialog()
    try:
        assert first.llm_base_url() == "https://api.deepseek.com/v1"
        first.llm_api_key_edit.setText("sk-deepseek-secret")

        # Same origin (path-only edit) keeps the typed key.
        first.llm_base_url_edit.setText("https://api.deepseek.com/beta/v1")
        assert first.llm_api_key() == "sk-deepseek-secret"

        # Different port on same host is a different origin -> clears key.
        first.llm_base_url_edit.setText("https://api.deepseek.com:8443/v1")
        assert first.llm_api_key() == ""

        # Switching provider preset clears key.
        first.llm_base_url_edit.setText("https://api.deepseek.com/v1")
        first.llm_api_key_edit.setText("sk-deepseek-secret")
        first.llm_provider_combo.setCurrentIndex(first.llm_provider_combo.findData("openai"))
        assert first.llm_api_key() == ""

        # Switching to custom clears key too.
        first.llm_api_key_edit.setText("sk-openai-secret")
        first.llm_provider_combo.setCurrentIndex(first.llm_provider_combo.findData("custom"))
        assert first.llm_api_key() == ""
    finally:
        first.close()

    # SettingsDialog
    settings = SettingsDialog(
        ClientConfig(
            mode=MODE_DIRECT,
            llm_base_url="https://api.deepseek.com/v1",
            llm_model="deepseek-chat",
        )
    )
    try:
        settings.llm_api_key_edit.setText("sk-settings-secret")
        # Same origin path edit keeps the key.
        settings.llm_base_url_edit.setText("https://api.deepseek.com/openai/v1")
        assert settings.llm_api_key_edit.text() == "sk-settings-secret"

        # Different host clears the key immediately.
        settings.llm_base_url_edit.setText("https://other.example.invalid/v1")
        assert not settings.llm_base_url_edit.isHidden()
        assert settings.llm_api_key_edit.text() == ""

        # Switching provider preset clears the key immediately.
        settings.llm_api_key_edit.setText("sk-other-secret")
        settings.llm_provider_combo.setCurrentIndex(settings.llm_provider_combo.findData("openai"))
        assert settings.llm_api_key_edit.text() == ""
    finally:
        settings.close()


def test_default_llm_connection_tester_validates_models_list_honestly(monkeypatch) -> None:
    """GET /models must distinguish confirmed model, missing model, and non-standard schema."""
    import httpx
    from wuwaterm_client.ui.error_presentation import SEVERITY_INFO, SEVERITY_WARN
    from wuwaterm_client.ui.first_run_dialog import _default_test_llm_connection

    # 1. Model present in data[].id -> confirmed.
    t_match = httpx.MockTransport(
        lambda _req: httpx.Response(
            200, json={"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]}
        )
    )
    ok_match = asyncio.run(
        _default_test_llm_connection(
            "https://api.deepseek.com/v1",
            "deepseek-chat",
            "sk-test",
            _test_transport=t_match,
        )
    )
    assert ok_match.ok is True
    assert ok_match.severity == SEVERITY_INFO
    assert ok_match.message == strings.FIRST_RUN_DIRECT_TEST_SUCCESS.format(model="deepseek-chat")

    # 2. Non-empty data[].id does NOT contain entered model -> warn, ok=False.
    missing = asyncio.run(
        _default_test_llm_connection(
            "https://api.deepseek.com/v1",
            "nonexistent-model",
            "sk-test",
            _test_transport=t_match,
        )
    )
    assert missing.ok is False
    assert missing.severity == SEVERITY_WARN
    assert missing.message == strings.FIRST_RUN_DIRECT_TEST_MODEL_NOT_FOUND.format(
        model="nonexistent-model"
    )

    # 3. Non-standard /models response without model list -> endpoint reachable only.
    t_nonstandard = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))
    reachable = asyncio.run(
        _default_test_llm_connection(
            "https://gateway.example.invalid/v1",
            "custom-model",
            "sk-test",
            _test_transport=t_nonstandard,
        )
    )
    assert reachable.ok is True
    assert reachable.severity == SEVERITY_INFO
    assert reachable.message == strings.FIRST_RUN_DIRECT_TEST_ENDPOINT_REACHABLE
    assert "custom-model" not in reachable.message

    # A real CONNECT must reach the configured proxy, just as it does in Core.
    async def probe_proxy():
        requests = []

        async def proxy(reader, writer):
            try:
                requests.append(await reader.readline())
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{port}")
            monkeypatch.setenv("no_proxy", "")
            outcome = await _default_test_llm_connection(
                "https://gateway.example.invalid/v1", "custom-model", "test-key"
            )
            assert requests == [b"CONNECT gateway.example.invalid:443 HTTP/1.1\r\n"]
            assert not outcome.ok

    asyncio.run(probe_proxy())


def test_active_dictionary_update_uses_running_core_pin_and_one_click(
    qapp, tmp_path, monkeypatch, managed_core, memory_vault
):
    from dataclasses import replace

    from PySide6.QtWidgets import QPushButton

    from wuwaterm_client import core_updates

    runtime = core_updates.RuntimeChoice(tmp_path / "wuwaterm-core.exe", "1.0.0", "selected")
    (tmp_path / "core-manifest.json").write_text(json.dumps({
        "version": runtime.version, "platform": "windows-x64", "entrypoint": runtime.executable.name,
        "api_protocol": {}, "data_contract": {"game_version": "4.0.0", "data_commit": "a" * 40},
    }), encoding="utf-8")
    monkeypatch.setattr(core_updates, "session_runtime", lambda: runtime)
    feed = ManagedDictionary(data_dir=tmp_path)
    window = MainWindow(ClientConfig(), dictionary_bootstrap=feed)
    old = replace(_READY, source_game_version="3.8.0", pinned_commit="b" * 40)
    managed_core.data_status = old
    try:
        feed.publish(old)
        assert "4.0.0" in window.global_banner.message_text
        managed_core.request_dictionary_update.assert_not_called()
        banner = window.global_banner
        banner.show_message("其他消息", "info")
        banner._close_button.click()
        feed.publish(old)
        assert "4.0.0" in banner.message_text
        banner._close_button.click()
        feed.publish(old)
        assert not banner.is_showing()
        feed.publish(replace(old, state=STATE_ERROR))
        assert "更新失败" in banner.message_text
        assert banner.message_text == describe_dictionary_snapshot(feed.snapshot())

        async def settle(*, on_status):
            downloading = replace(old, state="downloading", updating=True)
            on_status(downloading)
            assert "正在更新" in banner.message_text
            assert window.terms_view.search_button.isEnabled()
            on_status(replace(old, source_game_version="4.0.0", pinned_commit="a" * 40))

        async def update():
            managed_core.wait_until_data_settles = settle
            button = next(b for b in window.global_banner.findChildren(QPushButton)
                          if b.text() == strings.SETTINGS_DICTIONARY_UPDATE_BUTTON)
            button.click()
            await window._bootstrap_task

        asyncio.run(update())
        managed_core.request_dictionary_update.assert_awaited_once_with(
            force=False, base_url_prefix=None, protected_revisions=None
        )
        assert not window.global_banner.is_showing()
        feed.publish(replace(old, source_game_version="4.0.0"))
        assert "4.0.0" in window.global_banner.message_text
        feed.publish(replace(old, source_game_version="4.1.0"))
        assert not window.global_banner.is_showing()
    finally:
        window.close()


def test_an_automatic_core_fallback_is_announced_until_dismissed(
    managed_core, qapp, tmp_path: Path, monkeypatch, memory_vault
) -> None:
    from wuwaterm_client import core_updates

    runtime = core_updates.RuntimeChoice(None, "1.0.0", "builtin", fallback_from="1.2.3")
    monkeypatch.setattr(core_updates, "session_runtime", lambda: runtime)
    feed = ManagedDictionary(data_dir=tmp_path)
    window = MainWindow(ClientConfig(), dictionary_bootstrap=feed)
    managed_core.data_status = _READY
    try:
        feed.publish(_READY)
        assert window.global_banner.message_text == "1.2.3 启动失败，已自动回退到内置 Core。"
        window.global_banner._close_button.click()
        feed.publish(replace(_READY, revision="c" * 64))
        assert not window.global_banner.is_showing()
    finally:
        window.close()


def test_same_commit_supplementary_data_update_banner_requires_click_and_keeps_lookup(
    managed_core, qapp, tmp_path: Path, monkeypatch, memory_vault
) -> None:
    """Core 0.41.0 reporting data_current=False at the same pinned_commit prompts
    with a click-to-update banner; older Cores omitting data_current do not prompt."""
    from PySide6.QtWidgets import QPushButton

    from wuwaterm_client import core_updates

    commit = "a" * 40
    runtime = core_updates.RuntimeChoice(tmp_path / "wuwaterm-core.exe", "1.0.0", "selected")
    (tmp_path / "core-manifest.json").write_text(json.dumps({
        "version": runtime.version, "platform": "windows-x64", "entrypoint": runtime.executable.name,
        "api_protocol": {}, "data_contract": {"game_version": "4.0.0", "data_commit": commit},
    }), encoding="utf-8")
    monkeypatch.setattr(core_updates, "session_runtime", lambda: runtime)
    feed = ManagedDictionary(data_dir=tmp_path)
    window = MainWindow(ClientConfig(), dictionary_bootstrap=feed)
    same_commit_old_core = replace(_READY, source_game_version="4.0.0", pinned_commit=commit, data_current=None)
    stale = replace(same_commit_old_core, data_current=False)
    managed_core.data_status = stale
    try:
        # Older Core omitting data_current: no banner at the same pinned_commit.
        feed.publish(same_commit_old_core)
        assert not window.global_banner.is_showing()

        # Core 0.41.0 reporting data_current=False: prompt without silent download.
        feed.publish(stale)
        assert "官方词库有补充内容" in window.global_banner.message_text
        assert "更新期间仍可查词" in window.global_banner.message_text
        managed_core.request_dictionary_update.assert_not_called()

        async def settle(*, on_status):
            downloading = replace(stale, state="downloading", updating=True)
            on_status(downloading)
            assert "正在补充官方词库内容" in window.global_banner.message_text
            assert window.terms_view.search_button.isEnabled()
            on_status(replace(stale, data_current=True))

        async def update():
            managed_core.wait_until_data_settles = settle
            button = next(b for b in window.global_banner.findChildren(QPushButton)
                          if b.text() == strings.SETTINGS_DICTIONARY_UPDATE_BUTTON)
            button.click()
            await window._bootstrap_task

        asyncio.run(update())
        managed_core.request_dictionary_update.assert_awaited_once_with(
            force=False, base_url_prefix=None, protected_revisions=None
        )
        assert not window.global_banner.is_showing()
    finally:
        window.close()


def test_direct_mode_missing_dictionary_guides_to_local_dictionary_and_refreshes_on_ready(
    managed_core,
    qapp, tmp_path: Path, memory_vault
) -> None:
    """Missing local dictionary in direct mode must guide to local dictionary, not server URL."""
    from PySide6.QtWidgets import QPushButton

    bootstrap = _make_bootstrap(tmp_path)
    window = MainWindow(ClientConfig(mode=MODE_DIRECT), dictionary_bootstrap=bootstrap)
    try:
        # Both TermsView and StatusView point to local dictionary setup, not remote server URL.
        assert window.terms_view.empty_card._subtitle.text() == strings.EMPTY_DIRECT_DICTIONARY_SUBTITLE
        assert "服务器地址" not in window.terms_view.empty_card._subtitle.text()
        assert window.status_view._empty_card._subtitle.text() == strings.EMPTY_DIRECT_DICTIONARY_SUBTITLE
        assert "服务器地址" not in window.status_view._empty_card._subtitle.text()
        assert window.terms_view.search_button.toolTip() == strings.TOOLTIP_NEEDS_LOCAL_DICTIONARY
        assert window.status_view.refresh_button.toolTip() == strings.TOOLTIP_NEEDS_LOCAL_DICTIONARY

        panel = window.manuscript_view.knowledge_panel
        assert panel.status_label.text() == strings.KNOWLEDGE_EMPTY_LOCAL_DICTIONARY
        assert panel.submit_button.toolTip() == strings.KNOWLEDGE_EMPTY_LOCAL_DICTIONARY

        # The lookup action starts the existing bootstrap without a wizard or model key.
        window.show_page(main_window_module.PAGE_TERMS)
        assert window.setup_card.isHidden()
        action_buttons = window.terms_view.empty_card._action_host.findChildren(QPushButton)
        assert [b.text() for b in action_buttons] == [strings.WORKBENCH_DIRECT_NEEDS_SETUP]

        async def prepare():
            action_buttons[0].click()
            await window._bootstrap_task

        asyncio.run(prepare())
        assert not memory_vault
        window._sync_after_dictionary_change()
        assert window.terms_view.search_button.isEnabled() is True
        assert window.terms_view.empty_card.title_text == strings.EMPTY_TERMS_TITLE
        assert window.status_view.refresh_button.isEnabled() is True
        assert window.status_view._empty_card.title_text == strings.EMPTY_STATUS_TITLE
        assert panel.status_label.text() == strings.KNOWLEDGE_EMPTY_IDLE
        assert panel.submit_button.toolTip() == ""
    finally:
        window.close()


def test_empty_url_then_key_binds_to_first_url_and_clears_on_second_url(
    qapp, memory_vault
) -> None:
    """Typing a key before any URL must bind on URL A and clear on URL B in both dialogs."""
    # FirstRunDialog: switch to custom (empty URL), enter key, fill URL A, switch to URL B.
    first = FirstRunDialog()
    try:
        first.llm_provider_combo.setCurrentIndex(first.llm_provider_combo.findData("custom"))
        assert first.llm_base_url() == ""
        first.llm_api_key_edit.setText("sk-for-origin-a")

        # First valid origin keeps the key and binds it to origin A.
        first.llm_base_url_edit.setText("https://a.example.invalid/v1")
        assert first.llm_api_key() == "sk-for-origin-a"

        # Same-origin path edit keeps the key.
        first.llm_base_url_edit.setText("https://a.example.invalid/v2")
        assert first.llm_api_key() == "sk-for-origin-a"

        # Switching to origin B clears the key immediately.
        first.llm_base_url_edit.setText("https://b.example.invalid/v1")
        assert first.llm_api_key() == ""

        # Re-entering a key binds to origin B and clears on origin C.
        first.llm_api_key_edit.setText("sk-for-origin-b")
        first.llm_base_url_edit.setText("https://c.example.invalid/v1")
        assert first.llm_api_key() == ""
    finally:
        first.close()

    # SettingsDialog: start with empty custom URL, enter key, fill URL A, switch to URL B.
    settings = SettingsDialog(
        ClientConfig(
            mode=MODE_DIRECT,
            llm_provider_preset="custom",
            llm_base_url=None,
            llm_model=None,
        )
    )
    try:
        assert settings.llm_base_url_edit.text() == ""
        settings.llm_api_key_edit.setText("sk-settings-a")

        settings.llm_base_url_edit.setText("https://a.example.invalid/v1")
        assert settings.llm_api_key_edit.text() == "sk-settings-a"

        settings.llm_base_url_edit.setText("https://a.example.invalid/beta/v1")
        assert settings.llm_api_key_edit.text() == "sk-settings-a"

        settings.llm_base_url_edit.setText("https://b.example.invalid/v1")
        assert settings.llm_api_key_edit.text() == ""

        settings.llm_api_key_edit.setText("sk-settings-b")
        settings.llm_base_url_edit.setText("https://c.example.invalid/v1")
        assert settings.llm_api_key_edit.text() == ""
    finally:
        settings.close()


def test_first_run_dialog_allows_local_only_entry_mirror_prefix_and_offline_import(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_vault
) -> None:
    """Direct onboarding allows entering without API key, importing DB, and setting a mirror."""
    from wuwaterm_client import config as config_module

    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    bootstrap = ManagedDictionary(data_dir=tmp_path)
    dialog = FirstRunDialog(dictionary_bootstrap=bootstrap)
    try:
        # Local-only button is visible & enabled without an API key; hidden in remote mode.
        assert dialog.continue_button.isEnabled() is False
        assert dialog.local_only_button.isEnabled() is True
        assert dialog.local_only_button.isHidden() is False
        assert dialog.mirror_container.isHidden() is True

        dialog.select_mode(MODE_REMOTE)
        assert dialog.local_only_button.isHidden() is True
        dialog.select_mode(MODE_DIRECT)
        assert dialog.local_only_button.isHidden() is False

        # Collapsible mirror prefix validates HTTPS-only and blocks invalid entry.
        dialog.mirror_toggle_button.click()
        assert dialog.mirror_container.isHidden() is False
        dialog.mirror_prefix_edit.setText("http://mirror.example.invalid/data")
        dialog.local_only_button.click()
        assert dialog.result() != QDialog.DialogCode.Accepted
        assert dialog.mirror_prefix_error.is_showing() is True

        # Valid HTTPS mirror prefix + offline import directly from FirstRunDialog.
        dialog.mirror_prefix_edit.setText("https://mirror.example.invalid/WutheringData/")
        assert dialog.mirror_prefix_error.is_showing() is False

        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "terms.db").write_bytes(b"offline-terms")
        (bundle / "knowledge.db").write_bytes(b"offline-kb")

        dialog.import_dictionary_file(bundle / "terms.db")
        assert dialog.pending_import == bundle / "terms.db"
        assert not bootstrap.snapshot().terms_ready
        # Clicking local-only accepts without requiring an API key.
        dialog.local_only_button.click()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert dialog.accepted_without_llm() is True
        assert dialog.dictionary_mirror_prefix() == "https://mirror.example.invalid/WutheringData"
    finally:
        dialog.close()


def test_local_only_onboarding_persists_mirror_and_guides_gentle_settings_on_llm_actions(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_vault
) -> None:
    """Entering local-only persists config/mirror and surfaces gentle Settings hints on LLM calls."""
    from PySide6.QtWidgets import QPushButton

    from wuwaterm_client import config as config_module
    from wuwaterm_client.errors import ERROR_LLM_UNAVAILABLE, ClientError
    from wuwaterm_client.ui.error_presentation import SEVERITY_WARN

    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    bootstrap = _make_bootstrap(tmp_path)
    asyncio.run(bootstrap.update())

    class _LocalOnlyWizardStub:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def exec(self) -> int:
            return int(QDialog.DialogCode.Accepted)

        def selected_mode(self) -> str:
            return MODE_DIRECT

        def accepted_without_llm(self) -> bool:
            return True

        def dictionary_mirror_prefix(self) -> str | None:
            return "https://mirror.example.invalid/WutheringData"

    monkeypatch.setattr(main_window_module, "FirstRunDialog", _LocalOnlyWizardStub)

    window = MainWindow(ClientConfig(mode=MODE_DIRECT), dictionary_bootstrap=bootstrap)
    try:
        assert window.open_connection_setup() is True
        assert window.config.mode == MODE_DIRECT
        assert window.config.llm_base_url is None
        assert window.config.llm_model is None
        assert window.config.dictionary_mirror_prefix == "https://mirror.example.invalid/WutheringData"
        assert bootstrap.base_url_prefix == "https://mirror.example.invalid/WutheringData"
        assert isinstance(window.api_client, ManagedClient)
        assert window.api_client.has_llm_configured() is False

        # Triggering LLM-backed translation in TranslateView shows a gentle Settings prompt.
        opened_categories: list[int | None] = []
        monkeypatch.setattr(
            window,
            "_on_settings_clicked",
            lambda *, initial_category=None: opened_categories.append(initial_category),
        )
        window.translate_view._show_error(ClientError(ERROR_LLM_UNAVAILABLE))
        assert window.translate_view.banner.is_showing() is True
        assert window.translate_view.banner.property("severity") == SEVERITY_WARN
        assert window.translate_view.banner.message_text == strings.DIRECT_LLM_MISSING_KEY_BANNER
        banner_buttons = window.translate_view.banner.findChildren(QPushButton)
        settings_btn = next(
            btn for btn in banner_buttons if btn.text() == strings.ACTION_OPEN_LLM_SETTINGS
        )
        settings_btn.click()
        assert opened_categories == [1]

        # Triggering semantic track shortcut in ManuscriptView without LLM shows gentle hint.
        window.manuscript_view._shortcut_track(1)
        assert window.manuscript_view.llm_hint_banner.is_showing() is True
        assert (
            window.manuscript_view.llm_hint_banner.message_text
            == strings.DIRECT_LLM_MISSING_KEY_SEMANTIC_HINT
        )
        window.manuscript_view.clear_llm_hint_banner()
        assert window.manuscript_view.llm_hint_banner.is_showing() is False

        # Triggering whole-manuscript translation via TranslationRunner without LLM
        # degrades cleanly with a gentle Settings hint instead of crashing.
        async def fail_translate(*_args, **_kwargs):
            raise ClientError(ERROR_LLM_UNAVAILABLE)

        async def caps():
            return frozenset({"structure-check-v1"})

        monkeypatch.setattr(window.api_client, "translate_document", fail_translate)
        monkeypatch.setattr(window.api_client, "get_capabilities", caps)
        monkeypatch.setattr(window.manuscript_view, "confirm_discard", lambda: True)
        window.manuscript_view.source_edit.insertPlainText("这是一段需要模型翻译的句子。")
        qapp.processEvents()
        assert window.manuscript_view._payload["source"] == "这是一段需要模型翻译的句子。"
        runner = window.manuscript_view._controller.translator
        from segment_fixture import segment_text
        from wuwaterm_client.services.translation_runner import Translation

        pieces = segment_text("这是一段需要模型翻译的句子。")
        tr_run = Translation(
            generation=runner.translate_generation,
            source="这是一段需要模型翻译的句子。",
            direction=window.manuscript_view._payload["direction"],
            target="",
            count=len(pieces),
        )
        asyncio.run(runner.run_translation(tr_run))
        assert window.manuscript_view.llm_hint_banner.is_showing() is True
        assert (
            window.manuscript_view.llm_hint_banner.message_text
            == strings.DIRECT_LLM_MISSING_KEY_BANNER
        )
        assert strings.DIRECT_LLM_MISSING_KEY_STATUS in window.manuscript_view.status_label.text()
    finally:
        window.close()


def test_settings_dialog_views_edits_validates_and_clears_dictionary_mirror_prefix(
    managed_core,
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_vault
) -> None:
    """Settings mirror trial never leaks into service state; MainWindow syncs confirmed config."""
    from wuwaterm_client import config as config_module

    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    seen_prefixes: list[str | None] = []

    def record(**kwargs):
        seen_prefixes.append(kwargs["base_url_prefix"])

    managed_core.request_dictionary_update.side_effect = record
    bootstrap = _make_bootstrap(tmp_path)
    assert bootstrap.base_url_prefix is None

    # Repro: start with empty mirror -> trial mirror + update -> clear & save ->
    # service must NEVER retain the temporary trial mirror.
    empty_cfg = ClientConfig(mode=MODE_DIRECT, dictionary_mirror_prefix=None)
    trial_dialog = SettingsDialog(empty_cfg, dictionary_bootstrap=bootstrap)
    try:
        trial_dialog.mirror_prefix_edit.setText("https://trial.example.invalid/WutheringData/")
        trial_dialog._on_update_dictionary_clicked(force=False)
        assert seen_prefixes == ["https://trial.example.invalid/WutheringData"]
        assert bootstrap.base_url_prefix is None

        trial_dialog.mirror_prefix_edit.clear()
        trial_dialog._on_accepted()
        assert trial_dialog.result() == QDialog.DialogCode.Accepted
        saved_cfg = trial_dialog.result_config()
        assert saved_cfg.dictionary_mirror_prefix is None
    finally:
        trial_dialog.close()

    # MainWindow._apply_settings always syncs bootstrap's confirmed default even if
    # previous_config.dictionary_mirror_prefix == new_config.dictionary_mirror_prefix.
    window = MainWindow(empty_cfg, dictionary_bootstrap=bootstrap)
    try:
        bootstrap.set_base_url_prefix("https://stale.example.invalid/data")
        window._apply_settings(empty_cfg)
        assert bootstrap.base_url_prefix is None
        asyncio.run(bootstrap.update(force=True))
        assert seen_prefixes[-1] is None
    finally:
        window.close()

    # Editing, validating, clearing, and cancelling with an existing confirmed mirror.
    ManagedClient(ClientConfig(), bootstrap)
    bootstrap.set_base_url_prefix("https://initial.example.invalid/data")
    cfg = ClientConfig(
        mode=MODE_DIRECT,
        dictionary_mirror_prefix="https://initial.example.invalid/data",
    )
    dialog = SettingsDialog(cfg, dictionary_bootstrap=bootstrap)
    try:
        assert dialog.mirror_prefix_edit.text() == "https://initial.example.invalid/data"

        # Invalid mirror prefix is refused on accept and focuses page 3.
        dialog.mirror_prefix_edit.setText("http://bad.example.invalid/data")
        dialog._on_accepted()
        assert dialog.result() != QDialog.DialogCode.Accepted
        assert dialog.category_stack.currentIndex() == 3
        assert dialog.mirror_prefix_error.is_showing() is True

        # Updating dictionary uses the newly edited valid mirror prefix for that run
        # without mutating bootstrap's confirmed default.
        dialog.mirror_prefix_edit.setText("https://custom.example.invalid/WutheringData/")
        dialog._on_update_dictionary_clicked(force=True)
        assert seen_prefixes[-1] == "https://custom.example.invalid/WutheringData"
        assert bootstrap.base_url_prefix == "https://initial.example.invalid/data"

        # Clearing the field persists None in result_config().
        dialog.mirror_prefix_edit.clear()
        dialog._on_accepted()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert dialog.result_config().dictionary_mirror_prefix is None
    finally:
        dialog.close()


def test_first_run_dialog_disables_both_continue_actions_during_async_offline_import(
    managed_core,
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_vault
) -> None:
    """Async offline import disables both continue paths until completion or error."""
    import_entered = threading.Event()
    release_import = threading.Event()
    revision = "2" * 64
    should_fail = False

    def gated_validate(_source: Path):
        import_entered.set()
        release_import.wait(timeout=5.0)
        if should_fail:
            from wuwaterm_client.services.dictionary_bootstrap import DictionaryImportError

            raise DictionaryImportError("corrupt offline db")
        return SimpleNamespace(revision=revision, source_game_version="3.9.0")

    async def gated_import(source, **kwargs):
        await asyncio.to_thread(gated_validate, source)
        return _READY

    managed_core.import_dictionary.side_effect = gated_import
    source_terms = tmp_path / "offline" / "terms.db"
    source_terms.parent.mkdir(parents=True)
    source_terms.write_bytes(b"async-offline-terms")
    bootstrap = _make_bootstrap(tmp_path)

    async def scenario() -> None:
        nonlocal should_fail
        dialog = FirstRunDialog(dictionary_bootstrap=bootstrap)
        try:
            dialog.llm_api_key_edit.setText("sk-import-guard")
            assert dialog.continue_button.isEnabled() is True
            assert dialog.local_only_button.isEnabled() is True

            # 1. Success path: both buttons stay disabled while async import runs,
            #    and online bootstrap triggers are ignored while importing.
            dialog.import_dictionary_file(source_terms)
            assert await asyncio.to_thread(import_entered.wait, 5.0)
            assert dialog.continue_button.isEnabled() is False
            assert dialog.local_only_button.isEnabled() is False
            assert dialog.dictionary_import_button.isEnabled() is False

            # Direct handler calls and online bootstrap triggers are ignored while importing.
            dialog._on_local_only_clicked()
            dialog._on_continue_clicked()
            dialog._on_retry_bootstrap_clicked()
            dialog._maybe_start_dictionary_bootstrap()
            assert dialog.result() != QDialog.DialogCode.Accepted
            assert dialog._bootstrap_task is None
            assert dialog.bootstrap_started() is False
            managed_core.request_dictionary_update.assert_not_awaited()

            release_import.set()
            assert dialog._import_task is not None
            await dialog._import_task

            assert dialog.continue_button.isEnabled() is True
            assert dialog.local_only_button.isEnabled() is True
            assert dialog.dictionary_import_button.isEnabled() is True
            assert bootstrap.snapshot().terms_ready is True

            # 2. Failure path: buttons re-enable cleanly after import error.
            should_fail = True
            import_entered.clear()
            release_import.clear()
            dialog.import_dictionary_file(source_terms)
            assert await asyncio.to_thread(import_entered.wait, 5.0)
            assert dialog.continue_button.isEnabled() is False
            assert dialog.local_only_button.isEnabled() is False

            release_import.set()
            assert dialog._import_task is not None
            await dialog._import_task

            assert dialog.continue_button.isEnabled() is True
            assert dialog.local_only_button.isEnabled() is True
            assert dialog.dictionary_import_button.isEnabled() is True
            assert dialog.dictionary_banner.is_showing() is True
        finally:
            dialog.close()

    asyncio.run(scenario())


def test_workbench_memory_toggle_is_the_persisted_authorization(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, memory_vault
) -> None:
    """One authority: workbench toggle writes config; Settings starts from it."""
    from wuwaterm_client import config as config_module

    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    bootstrap = _make_bootstrap(tmp_path)
    window = MainWindow(
        ClientConfig(mode=MODE_DIRECT, send_user_memory_references=True),
        dictionary_bootstrap=bootstrap,
    )
    bar = window.manuscript_view.retrieval_bar
    assert bar.send_user_memory_references() is True

    # The user turns authorization off in the workbench mid-session.
    bar.memory_check.setChecked(False)
    assert window.config.send_user_memory_references is False
    assert ClientConfig.load(tmp_path).send_user_memory_references is False

    # A later Settings visit (saving unrelated fields) must not resurrect it.
    dialog = SettingsDialog(window.config, window)
    assert dialog.memory_send_check.isChecked() is False
    window._apply_settings(dialog.result_config())
    assert window.config.send_user_memory_references is False
    assert bar.send_user_memory_references() is False


def test_managed_model_save_refreshes_status_only_after_core_settles(qapp, tmp_path, monkeypatch):
    from dataclasses import replace
    from unittest.mock import AsyncMock, Mock

    from wuwaterm_client.core_manager import CoreDataStatus
    from wuwaterm_client.errors import ERROR_LLM_UNAVAILABLE, ClientError
    from wuwaterm_client.managed_client import ManagedDictionary

    bootstrap = ManagedDictionary(data_dir=tmp_path)
    window = MainWindow(ClientConfig(mode=MODE_DIRECT), dictionary_bootstrap=bootstrap)
    local = window.api_client
    status = CoreDataStatus(STATE_READY, "installed", True, True, False)
    client = Mock()
    client.get_meta = AsyncMock(return_value=MetaResult("1", "v1", None, None, None, 1, True, "test"))
    offline = frozenset({"structure-check-v1", "dictionary-identity-v1"})
    available = offline | {
        "semantic-review-v1", "translation-context-v1", "user-memory-context-v1",
        "long-doc-ledger-v1", "document-translation-v1",
    }
    client.get_capabilities = AsyncMock(return_value=available)
    manager = SimpleNamespace(running=True, data_status=status, client=client, stop=AsyncMock())
    monkeypatch.setattr(local, "manager", manager)

    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()

        async def reject(**fields):
            started.set()
            await release.wait()
            raise ClientError(ERROR_LLM_UNAVAILABLE)

        manager.update_llm_config = reject
        window._apply_settings(replace(window.config, llm_model="changed"))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not window.global_banner.is_showing()
        client.get_meta.assert_not_awaited()
        assert await local.get_capabilities() == offline
        release.set()
        await window.drain_closing_clients()
        assert window.global_banner.is_showing()
        assert await local.get_capabilities() == offline

        # Re-saving identical settings retries. A manual refresh during the
        # swap must not leave a stale "unconfigured" result on screen.
        started.clear()
        release.clear()

        async def accept(**fields):
            started.set()
            await release.wait()
            return {"configured": True}

        manager.update_llm_config = accept
        window._apply_settings(window.config)
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not window.global_banner.is_showing()
        window.status_view.refresh_meta(silent=False)
        await window.status_view._task
        assert window.status_view.model_configured_value.text() == strings.DIRECT_MODEL_APPLYING
        release.set()
        await window.drain_closing_clients()
        await asyncio.sleep(0)
        if window.status_view._task is not None:
            await window.status_view._task
        assert window.status_view.model_configured_value.text() == strings.STATUS_YES
        assert await local.get_capabilities() == available

    local.publish(status)
    try:
        asyncio.run(exercise())
    finally:
        window.close()


def _client_with_a_loaded_model(tmp_path, managed_core, monkeypatch, handler) -> ManagedClient:
    monkeypatch.setattr(managed_client, "_model_settings", lambda config: {"model": config.llm_model})
    managed_core.client = ApiClient("https://example.invalid", token_provider=lambda: "t",
                                    _test_transport=httpx.MockTransport(handler))
    managed_core.client._capabilities = frozenset({"document-translation-v1"})
    managed_core.data_status = _READY
    client = ManagedClient(ClientConfig(), ManagedDictionary(data_dir=tmp_path))
    client._applied, client._configured = 0, True
    return client


def test_a_request_after_a_model_save_waits_for_the_switch(tmp_path, managed_core, monkeypatch):
    """Core 0.37.0 switches only once the request in flight has ended, so a segmented
    translation asks for its next segment while the switch is still pending."""
    async def exercise():
        sent, drained, reached, release = [], asyncio.Event(), asyncio.Event(), asyncio.Event()
        model = "old"

        async def handler(request):
            sent.append(model)
            reached.set()
            await release.wait()
            return ds.answer(request, "ok")

        async def switch(**fields):
            nonlocal model
            await drained.wait()
            model = fields["model"]
            return {"configured": True}

        client = _client_with_a_loaded_model(tmp_path, managed_core, monkeypatch, handler)
        managed_core.update_llm_config = switch
        first = asyncio.create_task(client.translate("一", to="en"))
        await asyncio.wait_for(reached.wait(), 2)
        client.invalidate_runtime(replace(client.config, llm_model="new"))
        release.set()
        await first
        second = asyncio.create_task(client.translate("二", to="en"))
        await asyncio.sleep(0)
        assert not second.done()
        drained.set()
        await second
        assert sent == ["old", "new"]
        await client.aclose()

    asyncio.run(exercise())


def test_cancelling_a_request_that_waits_for_a_model_switch_leaves_it_running(tmp_path, managed_core, monkeypatch):
    """The inner client reports a cancelled call as an error, so a cancel that reached
    the switch would mark the saved model as failed."""
    async def exercise():
        started, finish, switches = asyncio.Event(), asyncio.Event(), []

        async def handler(request):
            started.set()
            await finish.wait()
            return httpx.Response(200, json={})

        async def switch(**fields):  # through the inner client, as CoreManager does
            switches.append(fields["model"])
            await managed_core.client._request("POST", "/v1/local/llm-config", json=fields)
            return {"configured": True}

        client = _client_with_a_loaded_model(tmp_path, managed_core, monkeypatch, handler)
        managed_core.update_llm_config = switch
        # Queued ahead of the save's own task, as a segment already due would be.
        request = asyncio.create_task(client.translate("一", to="en"))
        client.invalidate_runtime(replace(client.config, llm_model="new"))
        await asyncio.wait_for(started.wait(), 2)
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        finish.set()
        await client.start()
        assert switches == ["new"] and client.has_llm_configured() and not client.model_failed
        await client.aclose()

    asyncio.run(exercise())


def test_core_check_distinguishes_failures_without_rendering_transport_details(qapp, monkeypatch):
    import socket
    import ssl
    from http.client import IncompleteRead
    from io import BytesIO
    from unittest.mock import Mock
    from urllib.error import HTTPError, URLError

    from PySide6.QtWidgets import QWidget

    from wuwaterm_client import core_updates
    from wuwaterm_client.ui.core_settings import _CoreActions

    opener = Mock()
    monkeypatch.setattr(core_updates, "build_opener", lambda *_: opener)
    service = core_updates.CoreUpdateService()
    host = QWidget()
    actions = _CoreActions(host)
    detail = "private transport detail"
    errors = strings.CORE_CHECK_ERRORS
    certificate = ssl.SSLCertVerificationError(detail)
    certificate.verify_code = 20
    invalid_code = ssl.SSLCertVerificationError(detail)
    invalid_code.verify_code = detail
    short = BytesIO(b"[]")
    short.length = 9
    cases = (
        (HTTPError("", 403, detail, {}, None), strings.CORE_CHECK_HTTP.format(status=403)),
        (HTTPError("", 999, detail, {}, None), strings.CORE_CHECK_FAILED),
        (URLError(certificate), errors["certificate"] + strings.CORE_CHECK_CERTIFICATE_CODE.format(code=20)),
        (invalid_code, errors["certificate"]),
        (ssl.SSLCertVerificationError(detail), errors["certificate"]),
        (ssl.SSLError(detail), errors["tls"]),
        (URLError(TimeoutError(detail)), errors["timeout"]),
        (ConnectionResetError(detail), errors["connection"]),
        (URLError(socket.gaierror(detail)), errors["dns"]),
        (URLError(detail), strings.CORE_CHECK_FAILED),
        (IncompleteRead(detail.encode()), errors["truncated"]),
        (short, errors["truncated"]),
        (BytesIO(detail.encode()), errors["invalid_json"]),
        (BytesIO(b"{}"), errors["not_list"]),
        (BytesIO(b"[]"), strings.CORE_NO_RELEASES),
    )

    async def check():
        for response, expected in cases:
            opener.open.side_effect = [response]
            actions.start(service, None)
            await actions.task
            assert actions.message == expected
            assert detail not in actions.message

    asyncio.run(check())


def test_core_install_survives_settings_close_without_switching_the_running_core(
    qapp, tmp_path, monkeypatch, memory_vault
):
    from PySide6.QtWidgets import QWidget

    from wuwaterm_client import core_updates
    from wuwaterm_client.managed_client import ManagedDictionary

    choice = core_updates.RuntimeChoice(None, "1.1.0", "selected")
    monkeypatch.setattr(core_updates, "session_runtime", lambda: choice)
    feed = ManagedDictionary(data_dir=tmp_path)
    host = QWidget()
    config = ClientConfig(mode=MODE_DIRECT)
    service = core_updates.CoreUpdateService(app_dir=tmp_path)
    selected = "1.1.0"
    release = asyncio.Event()

    monkeypatch.setattr(core_updates, "editor_kernel_version", lambda: "0.4.9")

    async def available():
        return tuple(core_updates.CoreVersion(v, "v" + v, "0.4.10") for v in ("1.3.0", "1.2.0"))

    async def install(version):
        nonlocal selected
        await release.wait()
        selected = version
        return core_updates.CoreSelection(pending=selected)

    monkeypatch.setattr(service, "available", available)
    monkeypatch.setattr(service, "install", install)
    monkeypatch.setattr(
        service, "state", lambda *, list_installed: core_updates.CoreUpdateState(
            "1.0.0", core_updates.CoreSelection(pending=selected),
            core_updates.RuntimeChoice(None, selected, "selected"), (selected,) if list_installed else (),
        )
    )
    feed.owner = SimpleNamespace(
        manager=SimpleNamespace(running=True, handshake=SimpleNamespace(core_version="1.1.0")),
        updates=service,
    )

    async def exercise():
        dialog = SettingsDialog(config, host, dictionary_bootstrap=feed)
        dialog.category_buttons[3].click()
        card = dialog.core_settings
        assert "0.4.9" in card.editor.text() and "href" not in card.editor.text()
        card.check.click()
        await card.actions.task
        assert "WuwaTerm-Windows/releases/latest" in card.editor.text()
        card.versions.setCurrentIndex(1)
        card.install.click()
        dialog.reject()
        reopened = SettingsDialog(config, host, dictionary_bootstrap=feed)
        reopened.category_buttons[3].click()
        card = reopened.core_settings
        assert card.progress.is_running() and not card.check.isEnabled()
        assert "1.1.0" in card.next_start.text()
        release.set()
        await card.actions.task
        assert "1.2.0" in card.next_start.text()
        assert "1.1.0" in card.running.text()
        assert "1.0.0" in card.restore.text()
        assert card.versions.findData("1.2.0") == -1
        assert not card.install.isEnabled()
        card.versions.setCurrentIndex(0)
        assert card.install.isEnabled()
        assert "0.4.9" in card.editor.text() and "0.4.10" not in card.editor.text()
        assert card.restore.isVisibleTo(reopened)
        assert not card.progress.is_running()
        reopened.reject()

    asyncio.run(exercise())
    host.close()


def test_core_restore_is_offered_for_a_pending_only_choice(
    qapp, tmp_path, monkeypatch, memory_vault
):
    import sys

    from PySide6.QtWidgets import QWidget

    from wuwaterm_client import core_updates
    from wuwaterm_client.managed_client import ManagedDictionary

    install = tmp_path / "install"
    runtime = tmp_path / "core-versions" / "1.2.0"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    protocol = {
        "version": "v1",
        "min_client_protocol": "v1",
        "max_client_protocol": "v1",
        "local_control_version": "local-v1",
    }
    contract = {
        "terms_schema_version": 3,
        "min_readable_terms_schema": 2,
        "kb_builder_version": "2",
    }
    for root, version in ((install / "core", "1.0.0"), (runtime, "1.2.0")):
        root.mkdir(parents=True)
        (root / core_updates.WINDOWS_ENTRYPOINT).write_bytes(b"MZ")
        (root / core_updates.INNER_MANIFEST_NAME).write_text(
            json.dumps(
                {
                    "format": "wuwaterm-core-bundle-v1",
                    "version": version,
                    "source_commit": "a" * 40,
                    "platform": "windows-x64",
                    "entrypoint": core_updates.WINDOWS_ENTRYPOINT,
                    "api_protocol": protocol,
                    "data_contract": contract,
                }
            ),
            encoding="utf-8",
        )
        (root / "web").mkdir()
        (root / "web" / "workbench.json").write_text(json.dumps({
            "format": "wuwaterm-workbench-v1", "api_version": "v1", "local_control_version": "local-v1",
            "version": "2.1.0" if root == runtime else "2.0.1",
        }), encoding="utf-8")
    # A first install has no confirmed runtime, only a pending trial.
    core_updates.write_selection(
        core_updates.CoreSelection(pending="1.2.0"),
        core_updates.selection_path(tmp_path),
    )
    monkeypatch.setattr(
        core_updates,
        "session_runtime",
        lambda: core_updates.RuntimeChoice(None, "1.0.0", "builtin"),
    )
    feed = ManagedDictionary(data_dir=tmp_path / "data")
    service = core_updates.CoreUpdateService(app_dir=tmp_path, install_root=install)
    feed.owner = SimpleNamespace(
        manager=SimpleNamespace(running=False, handshake=None), updates=service
    )
    host = QWidget()
    try:
        dialog = SettingsDialog(
            ClientConfig(mode=MODE_DIRECT), host, dictionary_bootstrap=feed
        )
        dialog.category_buttons[3].click()
        card = dialog.core_settings
        assert card.restore.isVisibleTo(dialog)
        card.actions.versions = tuple(
            core_updates.CoreVersion(v, "v" + v) for v in ("1.2.0", "1.0.0", "0.9.0")
        )
        card.refresh()
        assert card.versions.count() == 1 and card.versions.itemData(0) == "0.9.0"
        assert card.versions.currentIndex() == -1 and not card.install.isEnabled()
        assert "2.1.0" in card.next_start.text() and "2.0.1" not in card.next_start.text()
        assert "1.0.0" in card.restore.text()
        card.restore.click()
        assert "2.0.1" in card.next_start.text() and "2.1.0" not in card.next_start.text()
        assert card.versions.currentData() == "1.2.0" and card.install.isEnabled()
        record = core_updates.read_selection(core_updates.selection_path(tmp_path))
        assert record.pending is None
        assert record.confirmed is None
        assert not card.restore.isVisibleTo(dialog)
        dialog.reject()
    finally:
        host.close()


def test_closing_during_handshake_reaps_the_only_child(qapp, tmp_path, monkeypatch):
    import sys

    from wuwaterm_client import core_manager

    # A silent child keeps the handshake pending well past the close.
    command = (sys.executable, "-c", "import sys; sys.stdin.buffer.read()")
    monkeypatch.setattr(core_manager, "managed_core_command", lambda: command)
    launches = []
    spawn = core_manager.CoreManager._spawn

    async def capture(manager, argv):
        await spawn(manager, argv)
        launches.append(manager._process)

    monkeypatch.setattr(core_manager.CoreManager, "_spawn", capture)

    async def exercise():
        remote = await MainWindow.launch(ClientConfig(mode=MODE_REMOTE))
        remote.close()
        await remote.drain_closing_clients()
        assert not launches
        window = await MainWindow.launch(ClientConfig(), data_dir=tmp_path)
        manager = window.api_client.manager
        try:
            await asyncio.wait_for(manager.first_spawn.wait(), timeout=5)
            assert manager.running and manager.handshake is None
        finally:
            window.close()
            await asyncio.wait_for(window.drain_closing_clients(), timeout=5)
        assert len(launches) == 1 and launches[0].returncode is not None
        assert not manager.running

    asyncio.run(exercise())


def test_a_user_request_restarts_an_exited_core_once_and_background_reads_do_not(
    tmp_path, managed_core
):
    async def exercise():
        launches, fail = [], False

        async def start(**kwargs):
            launches.append(kwargs)
            await asyncio.sleep(0)
            if fail:
                raise CoreManagerError("the child did not come up")
            managed_core.running = True

        managed_core.start = start
        managed_core.data_status = _READY
        client = ManagedClient(ClientConfig(), ManagedDictionary(data_dir=tmp_path))

        def exit_core():
            managed_core.running = False
            client._offline()

        client.publish(_READY)
        exit_core()
        assert client.is_configured
        assert not client.official_collision_source().ready
        with pytest.raises(ClientError) as caught:
            await client.get_meta()
        assert caught.value.code == ERROR_CORE_DISCONNECTED and not launches

        await asyncio.gather(client.get_capabilities(), client.get_capabilities())
        assert len(launches) == 1

        exit_core()
        fail = True
        launches.clear()
        results = await asyncio.gather(
            client.get_capabilities(), client.get_capabilities(), return_exceptions=True
        )
        assert [error.code for error in results] == [ERROR_CORE_START_FAILED] * 2
        assert len(launches) == 1
        assert client.is_configured
        await client.aclose()
        with pytest.raises(ClientError):
            await client.get_capabilities()
        assert len(launches) == 1

    asyncio.run(exercise())


def test_status_refresh_is_not_offered_while_the_core_is_down(qapp, tmp_path, managed_core):
    from PySide6.QtWidgets import QPushButton

    feed = _make_bootstrap(tmp_path)
    window = MainWindow(ClientConfig(), dictionary_bootstrap=feed)
    status = window.status_view
    meta = MetaResult("1", "v1", None, None, None, 1, False, "test")

    async def start(**kwargs):
        managed_core.running = True

    async def refresh():
        status.refresh_meta(silent=False)
        await status._task

    async def exercise():
        managed_core.start = start
        managed_core.data_status = _READY
        managed_core.client.get_meta.return_value = meta
        managed_core.client.get_capabilities.return_value = frozenset()
        feed.publish(_READY)
        await refresh()

        # The process has died but the client has not noticed yet.
        managed_core.client.get_meta.side_effect = ClientError(ERROR_CORE_DISCONNECTED)
        await refresh()
        assert status._banner.is_showing()
        managed_core.running = False
        window.api_client._offline()

        assert not status.refresh_button.isEnabled()
        assert not status._banner.is_showing()
        entry = status._empty_card._action_host.findChildren(QPushButton)
        assert [button.text() for button in entry] == [strings.ACTION_OPEN_DICTIONARY_SETTINGS]

        managed_core.client.get_meta.side_effect = None
        # Passive collision refresh must leave the child stopped. A person
        # clicking the collision retry is a new foreground request.
        view = window.manuscript_view
        view._refresh_my_terms()
        assert window.api_client.core_down
        view.retry_official_collision_check()
        await view._collision_reconnect
        assert not window.api_client.core_down
        assert status.refresh_button.isEnabled()

    try:
        asyncio.run(exercise())
    finally:
        window.close()
