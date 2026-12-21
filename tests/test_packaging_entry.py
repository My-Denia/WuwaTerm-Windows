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
    from test_dictionary_bootstrap import _write_minimal_terms_db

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
                if request.url.path in ("/v1/translations", "/v1/semantic-reviews"):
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


def _write_old_generation_data(data_dir: Path) -> tuple[str, Path, Path]:
    """Write a pre-zh-Hant schema-3 dictionary and builder-3 knowledge database."""
    import hashlib
    import json
    import sqlite3

    import shutil
    from wuwaterm.constants import ARIKATSU_REQUIRED_SOURCE_FILES, get_source_profile


    profile = get_source_profile(None)
    pinned = str(profile.pinned_commit)
    revision = pinned
    revision_dir = data_dir / "revisions" / revision
    revision_dir.mkdir(parents=True)
    source = revision_dir / "source"
    source.mkdir()
    role_id = 1603
    role = {
        "Id": role_id,
        "Name": f"RoleInfo_{role_id}_Name",
        "NickName": f"RoleInfo_{role_id}_NickName",
        "Introduction": "",
        "Tag": [],
        "ElementId": 0,
        "PartyId": 0,
        "InitWeaponItemId": 0,
    }
    texts = {
        "zh-Hans": {
            f"RoleInfo_{role_id}_Name": "长离",
            f"RoleInfo_{role_id}_NickName": "长离之剑",
        },
        "zh-Hant": {
            f"RoleInfo_{role_id}_Name": "長離",
            f"RoleInfo_{role_id}_NickName": "長離之劍",
        },
        "en": {
            f"RoleInfo_{role_id}_Name": "Changli",
            f"RoleInfo_{role_id}_NickName": "Changli Blade",
        },
        "ja": {
            f"RoleInfo_{role_id}_Name": "长离日",
            f"RoleInfo_{role_id}_NickName": "长离之剑日",
        },
        "ko": {
            f"RoleInfo_{role_id}_Name": "长离韩",
            f"RoleInfo_{role_id}_NickName": "长离之剑韩",
        },
    }
    for relative in ARIKATSU_REQUIRED_SOURCE_FILES:
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative == "README.md":
            body = (
                "# WW_Data\n\n"
                f"> Game Version: {profile.expected_game_version}\n"
                f"> Resource Version: {profile.expected_resource_version}\n"
                f"> Changelist: {profile.expected_changelist}\n"
            )
        elif relative.startswith("Textmaps/") and relative.endswith("/MultiText.json"):
            if "multi_text_1sthalf" in relative:
                body = "[]"
            else:
                rows = [
                    {"Id": key, "Content": value}
                    for key, value in texts.get(relative.split("/")[1], {}).items()
                ]
                body = json.dumps(rows, ensure_ascii=False)
        elif relative == "BinData/role/roleinfo.json":
            body = json.dumps([role], ensure_ascii=False)
        else:
            body = "[]"
        path.write_text(body, encoding="utf-8")
    files = {
        path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(source.rglob("*"))
        if path.is_file()
    }
    (source / ".wuwaterm-source.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "fetch_method": "http",
                "profile": profile.name,
                "repo_url": profile.repo_url,
                "commit": pinned,
                "files": files,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    mirror = data_dir / "mirror" / pinned
    shutil.copytree(source, mirror)
    assert len(files) == 40
    for name in list(files):
        if "zh-Hant" in name or "1sthalf" in name or "flowstate.json" in name:
            (source / name).unlink()
            del files[name]
    assert len(files) == 35
    marker = source / ".wuwaterm-source.json"
    payload = json.loads(marker.read_text())
    payload["files"] = files
    marker.write_text(json.dumps(payload), encoding="utf-8")
    terms = revision_dir / "terms.db"
    knowledge = revision_dir / "knowledge.db"
    exe = os.environ["OLD_CORE"]
    for cmd, db, extra in [("build-db", terms, []), ("build-kb", knowledge, ["--terms-db", str(terms)])]:
        subprocess.run([exe, cmd, "--data-dir", str(source), "--db", str(db),
                        "--profile", "arikatsu", "--atomic", *extra], check=True, timeout=180)
    with sqlite3.connect(terms) as conn:
        assert "zh-Hant" not in conn.execute("SELECT sql FROM sqlite_master WHERE name='term_localizations'").fetchone()[0]
        assert conn.execute("SELECT count(*) FROM term_localizations").fetchone()[0] > 0
    with sqlite3.connect(knowledge) as conn:
        assert conn.execute("SELECT value FROM kb_metadata WHERE key='kb_builder_version'").fetchone()[0] == "3"
    (data_dir / "active.json").write_text(
        json.dumps(
            {
                "format": 1,
                "revision": revision,
                "terms": True,
                "knowledge": True,
                "source_game_version": profile.expected_game_version,
                "pinned_commit": pinned,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return revision, terms, knowledge


@pytest.mark.skipif(not os.getenv("WUWATERM_CORE_EXECUTABLE"), reason="requires a release bundle")
def test_extracted_core_migrates_old_generation_data_once(tmp_path, monkeypatch):
    """The packaged Core reads old schema-3/builder-3 data, upgrades once, then no-ops."""
    import asyncio
    import hashlib
    import json
    import sqlite3

    from wuwaterm.constants import TERMS_BUILDER_VERSION
    from wuwaterm.knowledge_db import KB_BUILDER_VERSION
    import functools
    import http.server
    import ssl
    import threading
    from wuwaterm_client.core_manager import CoreManager, CoreManagerError

    for key in ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "HOME"):
        directory = tmp_path / key
        directory.mkdir()
        monkeypatch.setenv(key, str(directory))
    cert = tmp_path / "cert.pem"
    keyfile = tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", str(keyfile), "-out", str(cert), "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1"], check=True)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    core = Path(os.environ["WUWATERM_CORE_EXECUTABLE"]).resolve()
    manifest = json.loads((core.parent / "core-manifest.json").read_text(encoding="utf-8"))
    data_dir = tmp_path / "data"
    revision, old_terms, old_knowledge = _write_old_generation_data(data_dir)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(data_dir / "mirror"))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, keyfile)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    prefix = f"https://127.0.0.1:{server.server_port}"
    old_terms_bytes = old_terms.read_bytes()
    old_knowledge_bytes = old_knowledge.read_bytes()

    async def exercise():
        manager = CoreManager(
            data_dir=data_dir, startup_timeout=60.0, shutdown_timeout=30.0
        )
        await manager.start()
        try:
            assert manager.handshake is not None
            assert manager.handshake.core_version == manifest["version"]
            status = manager.data_status
            assert status is not None
            assert (
                status.state,
                status.revision,
                status.terms_ready,
                status.knowledge_ready,
            ) == ("ready", revision, True, True)
            old = await manager.client.lookup_terms("长离")
            assert old.matches and old.matches[0].en == "Changli"

            pointer = (data_dir / "active.json").read_bytes()
            assert await manager.request_dictionary_update(force=False, base_url_prefix=prefix + "/missing")
            with pytest.raises(CoreManagerError):
                await manager.wait_until_data_settles(timeout=90)
            assert manager.data_status.state == "error"
            assert (data_dir / "active.json").read_bytes() == pointer
            assert old_terms.read_bytes() == old_terms_bytes
            assert old_knowledge.read_bytes() == old_knowledge_bytes
            assert (await manager.client.lookup_terms("长离")).matches[0].en == "Changli"
            assert await manager.request_dictionary_update(
                force=False, base_url_prefix=prefix, protected_revisions=None
            )
            settled = await manager.wait_until_data_settles(timeout=240.0)
            assert (settled.state, settled.terms_ready, settled.knowledge_ready) == (
                "ready",
                True,
                True,
            )
            assert settled.revision and settled.revision != revision
            new_revision = settled.revision
            new_terms = data_dir / "revisions" / new_revision / "terms.db"
            new_knowledge = data_dir / "revisions" / new_revision / "knowledge.db"
            with sqlite3.connect(new_terms) as conn:
                flag = conn.execute(
                    "SELECT value FROM metadata WHERE key = 'terms_builder_version'"
                ).fetchone()
                hant_rows = conn.execute(
                    "SELECT COUNT(*) FROM term_localizations WHERE lang = 'zh-Hant'"
                ).fetchone()[0]
            assert flag is not None and flag[0] == TERMS_BUILDER_VERSION
            assert hant_rows > 0
            with sqlite3.connect(new_knowledge) as conn:
                kb_builder = conn.execute(
                    "SELECT value FROM kb_metadata WHERE key = 'kb_builder_version'"
                ).fetchone()
                quick_check = [
                    str(row[0]).strip().lower()
                    for row in conn.execute("PRAGMA quick_check")
                ]
            assert kb_builder is not None and kb_builder[0] == KB_BUILDER_VERSION
            assert quick_check == ["ok"]

            zh_hant = await manager.client.lookup_terms("長離")
            assert zh_hant.matches and (
                zh_hant.matches[0].zh,
                zh_hant.matches[0].en,
            ) == ("长离", "Changli")
            localized = await manager.client.lookup_localized_terms("長離", "zh")
            assert localized.matches and localized.matches[0].en == "Changli"

            revision_dirs = sorted(
                entry.name
                for entry in (data_dir / "revisions").iterdir()
                if entry.is_dir()
            )
            new_terms_sha = hashlib.sha256(new_terms.read_bytes()).hexdigest()
            new_knowledge_sha = hashlib.sha256(new_knowledge.read_bytes()).hexdigest()
            assert await manager.request_dictionary_update(
                force=False, base_url_prefix=prefix, protected_revisions=None
            )
            again = await manager.wait_until_data_settles(timeout=240.0)
            assert again.state == "ready" and again.revision == new_revision
            assert sorted(
                entry.name
                for entry in (data_dir / "revisions").iterdir()
                if entry.is_dir()
            ) == revision_dirs
            assert hashlib.sha256(new_terms.read_bytes()).hexdigest() == new_terms_sha
            assert (
                hashlib.sha256(new_knowledge.read_bytes()).hexdigest()
                == new_knowledge_sha
            )
            assert old_terms.read_bytes() == old_terms_bytes
            assert old_knowledge.read_bytes() == old_knowledge_bytes
        finally:
            await manager.stop()
        assert not manager.running

    try:
        asyncio.run(asyncio.wait_for(exercise(), timeout=300.0))
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
