"""Exercise the client startup self-check in a fresh process."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

CLIENT_ROOT = Path(__file__).resolve().parents[1]

_SELF_CHECK_PROGRAM = """
from wuwaterm_client.app import SELF_CHECK_FLAG, run

raise SystemExit(run(["WuwaTerm", SELF_CHECK_FLAG]))
"""


def test_self_check_starts_up_and_exits_without_a_window() -> None:
    """Exercise startup in a fresh headless process, with its own Qt event loop."""
    pytest.importorskip("PySide6")
    pytest.importorskip("qasync")

    environment = dict(os.environ)
    # A child does not inherit pytest's `pythonpath` setting, and an editable
    # install is not something a test should assume about the machine.
    environment["PYTHONPATH"] = str(CLIENT_ROOT / "src")
    # conftest.py pins this for the parent; the child needs it in its own
    # environment, and this is the same headless platform build.ps1 uses
    # against the packaged artifact.
    environment["QT_QPA_PLATFORM"] = "offscreen"

    completed = subprocess.run(
        [sys.executable, "-c", _SELF_CHECK_PROGRAM],
        capture_output=True,
        text=True,
        env=environment,
        timeout=300,
    )

    assert completed.returncode == 0, completed.stderr


@pytest.mark.skipif(not os.getenv("WUWATERM_CORE_EXECUTABLE"), reason="requires a release bundle")
def test_workbench_with_extracted_core(tmp_path, monkeypatch):
    """Exercise the extracted runtime with a synthetic dictionary, no model or download."""
    import asyncio
    import dataclasses
    import json

    import qasync
    from PySide6.QtWidgets import QApplication

    from wuwaterm_client.config import ClientConfig
    from wuwaterm_client.errors import ERROR_LLM_UNAVAILABLE, ClientError
    from wuwaterm_client.managed_client import ManagedClient
    from wuwaterm_client.ui.main_window import MainWindow

    source = tmp_path / "terms.db"
    _write_minimal_terms_db(source)
    original = source.read_bytes()
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)

    async def exercise():
        window = MainWindow(ClientConfig(mode="remote"))
        window.show()
        try:
            assert window.dictionary_bootstrap.owner is None
            assert window.switch_mode("direct")
            await window.drain_closing_clients()
            local = window.api_client
            assert isinstance(local, ManagedClient)
            lock = json.loads((CLIENT_ROOT / "core-lock.json").read_text(encoding="utf-8"))
            assert local.manager.handshake is not None
            assert local.manager.handshake.core_version == lock["version"]
            assert local.manager.data_status.bootstrap_required
            assert local.current_origin is None
            dialog = window._new_settings_dialog()
            dialog._select_category(3)
            dialog.show()
            # The dialog handles import errors itself. Record only status
            # codes, never the device headers, source path or response body.
            import_status = []

            async def record_import(response):
                if response.request.url.path == "/v1/local/data/import":
                    import_status.append(response.status_code)

            local.manager.client._client.event_hooks["response"].append(record_import)
            dialog.import_dictionary_file(source)
            await dialog._dict_task
            assert import_status == [200]
            assert local.is_configured and source.read_bytes() == original
            assert (await local.lookup_terms("测试")).matches[0].en == "test"
            dialog.close()
            window._apply_settings(dataclasses.replace(window.config, translate_timeout_seconds=90))
            await window.drain_closing_clients()
            assert not (await local.get_meta()).llm_configured
            assert window.switch_mode("remote")
            setup = window._build_pairing_dialog(None)
            setup.select_mode("direct")
            setup._maybe_start_dictionary_bootstrap()
            assert window.dictionary_bootstrap.owner is None
            assert not window.dictionary_bootstrap.snapshot().error
            setup.import_dictionary_file(source)
            assert setup.pending_import == source
            setup.reject()

            async def unexpected_download(**kwargs):
                pytest.fail("existing dictionaries must not trigger an update")

            monkeypatch.setattr(window.dictionary_bootstrap, "update", unexpected_download)
            assert window.switch_mode("direct")
            window._finish_dictionary_setup(window._build_pairing_dialog(None))
            await window._bootstrap_task
            await window.drain_closing_clients()
            assert not local.manager.running
            assert window.api_client.is_configured
            assert (await window.api_client.get_meta()).term_count == 1
            local = window.api_client
            await local.manager.stop()
            local._offline()
            reconnect = window._new_settings_dialog()
            reconnect._select_category(3)
            reconnect.update_dictionary_button.click()
            await reconnect._dict_task
            reconnect.close()
            assert local.is_configured

            async def reject_change(**fields):
                raise ClientError(ERROR_LLM_UNAVAILABLE, status_code=503)

            monkeypatch.setattr(local.manager, "update_llm_config", reject_change)
            await local.invalidate_runtime(dataclasses.replace(window.config, llm_model="new"))
            assert local.is_configured
            assert (await local.lookup_terms("测试")).matches[0].en == "test"

            async def reject_draft(request):
                if request.url.path in ("/v1/documents/translations", "/v1/semantic-reviews"):
                    pytest.fail("a draft reached the old configuration")

            local.manager.client._client.event_hooks["request"].append(reject_draft)
            with pytest.raises(ClientError) as failure:
                await local.translate("draft")
            assert failure.value.code == ERROR_LLM_UNAVAILABLE
            with pytest.raises(ClientError) as failure:
                await local.semantic_review("draft", "译文", "en-zh")
            assert failure.value.code == ERROR_LLM_UNAVAILABLE
            local.manager.client._client.event_hooks["request"].remove(reject_draft)
        finally:
            window.close()
            await window.drain_closing_clients()
        assert not window.api_client.manager.running

    with qasync.QEventLoop(app) as loop:
        loop.run_until_complete(asyncio.wait_for(exercise(), timeout=120))


def _write_minimal_terms_db(path: Path) -> None:
    import sqlite3

    from wuwaterm.db import SCHEMA, SCHEMA_VERSION

    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, "
            "zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "test", "min.json", "1", "k1", "测试", "test",
                "测试", "test", "ce shi", "cs", 0,
            ),
        )
        conn.execute(
            "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
            "VALUES (1, 'ja', 'テスト', 'テスト')"
        )
        conn.commit()
    finally:
        conn.close()
