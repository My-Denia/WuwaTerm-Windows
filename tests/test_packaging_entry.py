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
def test_workbench_with_extracted_core(tmp_path):
    """Exercise the extracted runtime with a synthetic dictionary, no model or download."""
    import asyncio
    import dataclasses

    import qasync
    from PySide6.QtWidgets import QApplication
    from test_dictionary_bootstrap import _write_minimal_terms_db

    from wuwaterm_client.config import ClientConfig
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
            assert window.switch_mode("direct")
            await window.drain_closing_clients()
            assert not local.manager.running
            assert window.api_client.is_configured
            assert (await window.api_client.get_meta()).term_count == 1
        finally:
            window.close()
            await window.drain_closing_clients()
        assert not window.api_client.manager.running

    with qasync.QEventLoop(app) as loop:
        loop.run_until_complete(asyncio.wait_for(exercise(), timeout=120))
