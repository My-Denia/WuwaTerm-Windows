"""The Core version choice: stable listing, compatibility and one pinned session."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QWidget

from wuwaterm_client import core_updates
from wuwaterm_client.config import ClientConfig
from wuwaterm_client.core_manager import CoreManagerError, CoreStartError
from wuwaterm_client.errors import ERROR_CORE_START_FAILED, ClientError
from wuwaterm_client.managed_client import ManagedClient, ManagedDictionary
from wuwaterm_client.ui.core_settings import CoreSettings

FIELDS = {
    "base_url": "https://example.invalid/v1",
    "model": "model",
    "api_key": "key",
    "provider_preset": "",
    "timeout_seconds": 60,
}


@pytest.fixture(autouse=True)
def _fresh_session():
    core_updates._reset_session_choice()
    yield
    core_updates._reset_session_choice()


def _protocol(**changes):
    return {
        "version": "v1",
        "min_client_protocol": "v1",
        "max_client_protocol": "v1",
        "local_control_version": "local-v1",
        **changes,
    }


def _contract(terms: int = 3, readable: int = 2, kb: str = "2") -> dict:
    return {
        "terms_schema_version": terms,
        "min_readable_terms_schema": readable,
        "kb_builder_version": kb,
    }


def _identity(version: str, **contract) -> dict:
    return {
        "format": "wuwaterm-core-bundle-v1",
        "version": version,
        "source_commit": "a" * 40,
        "platform": "windows-x64",
        "entrypoint": core_updates.WINDOWS_ENTRYPOINT,
        "api_protocol": _protocol(),
        "data_contract": _contract(**contract),
    }


def _write_identity(root: Path, version: str, **contract) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / core_updates.INNER_MANIFEST_NAME).write_text(
        json.dumps(_identity(version, **contract)), encoding="utf-8"
    )


def _runtime(app: Path, version: str, **contract) -> Path:
    directory = core_updates.versions_dir(app) / version
    directory.mkdir(parents=True)
    executable = directory / core_updates.WINDOWS_ENTRYPOINT
    executable.write_bytes(b"MZ")
    _write_identity(directory, version, **contract)
    return executable


def _frozen(monkeypatch, tmp_path, builtin_version: str = "1.0.0") -> Path:
    install = tmp_path / "install"
    monkeypatch.setattr(core_updates, "local_app_dir", lambda: tmp_path / "local")
    monkeypatch.setattr(core_updates, "install_dir", lambda: install)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    _write_identity(install / "core", builtin_version)
    return install


def _release_item(tag: str, *, draft=False, prerelease=False, assets=True) -> dict:
    version = tag.removeprefix("v")
    names = (
        [
            f"wuwaterm-core-{version}-windows-x64.zip",
            "release-manifest.json",
            "SHA256SUMS",
        ]
        if assets
        else ["notes.txt"]
    )
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "assets": [{"name": name} for name in names],
    }


class _FakeManager:
    """The CoreManager surface a managed start uses, with no process."""

    def __init__(self, *, core_version: str, terms_ready=True, knowledge_ready=True, broken=()):
        self.broken = list(broken)  # the commands whose start fails; None is the built-in
        self.calls: list[tuple] = []
        self.handshake = SimpleNamespace(core_version=core_version)
        self.data_status = SimpleNamespace(
            terms_ready=terms_ready, knowledge_ready=knowledge_ready
        )
        self.running = False
        self.client = None

    async def start(self, *, llm_config=None, command=None):
        self.calls.append(("start", llm_config, command))
        if command in self.broken:
            raise CoreStartError("the managed Core did not start")
        self.running = True
        self.client = object()

    async def stop(self):
        self.calls.append(("stop",))
        self.running = False
        self.client = None

    async def update_llm_config(self, **fields):
        self.calls.append(("config", fields))
        return {"configured": bool(fields.get("api_key"))}


def _client(tmp_path: Path) -> ManagedClient:
    return ManagedClient(ClientConfig(), ManagedDictionary(data_dir=tmp_path / "data"))


def test_stable_versions_requires_complete_non_web_releases():
    first = _release_item("v0.29.1")
    first["assets"].extend([
        {"name": "wuwaterm_text_kernel-0.4.10-cp311-abi3-win_amd64.whl"},
        {"name": "wuwaterm_text_kernel-0.4.11-cp311-abi3-manylinux_2_34_x86_64.whl"},
    ])
    payload = json.dumps([
        first,
        _release_item("web-v0.9.1"),
        _release_item("v0.30.0", draft=True),
        _release_item("v0.31.0", prerelease=True),
        _release_item("v0.28.0"),
        _release_item("v0.27.0", assets=False),
    ]).encode()
    latest, older = core_updates.stable_versions(payload)
    assert (latest.version, older.version) == ("0.29.1", "0.28.0")
    assert latest.offers_newer_kernel("0.4.9")
    assert not latest.offers_newer_kernel("0.4.10")
    assert not older.offers_newer_kernel("0.4.8")


def test_a_core_must_speak_v1_and_local_v1():
    assert core_updates.speaks_client(_protocol())
    assert not core_updates.speaks_client(_protocol(local_control_version="local-v0"))
    assert not core_updates.speaks_client(
        _protocol(version="v2", min_client_protocol="v2", max_client_protocol="v2")
    )
    assert not core_updates.speaks_client(_protocol(max_client_protocol="v0"))


def test_data_contracts_must_be_readable_both_ways():
    assert core_updates.data_contracts_compatible(_contract(4, 2), _contract(4, 3))
    # The review's example: 2-3 writes 3, 3-4 writes 4 - overlapping but not
    # rollback-safe, because the first cannot read 4.
    assert not core_updates.data_contracts_compatible(_contract(3, 2), _contract(4, 3))
    # A different knowledge builder writes an unreadable knowledge database.
    assert not core_updates.data_contracts_compatible(
        _contract(3, 2, kb="2"), _contract(3, 2, kb="3")
    )


def test_selection_record_round_trips_and_handles_unreadable_data(tmp_path):
    path = tmp_path / "core-selection.json"
    assert core_updates.read_selection(path) == core_updates.CoreSelection()
    record = core_updates.CoreSelection(
        confirmed="1.2.3",
        previous="1.1.0",
        pending="1.3.0",
        failed=(core_updates.CoreFailure("1.3.0", "boom"),),
    )
    core_updates.write_selection(record, path)
    assert core_updates.read_selection(path) == record

    path.write_text("{", encoding="utf-8")
    assert core_updates.read_selection(path) == core_updates.CoreSelection()


def test_session_trials_pending_once_and_promotes(tmp_path, monkeypatch):
    _frozen(monkeypatch, tmp_path)
    executable = _runtime(tmp_path / "local", "1.2.3")
    core_updates.write_selection(core_updates.CoreSelection(pending="1.2.3"))

    choice = core_updates.session_runtime()
    assert (choice.origin, choice.version, choice.fallback_from) == (
        "selected",
        "1.2.3",
        None,
    )
    assert choice.executable == executable
    assert core_updates.session_trial_version() == "1.2.3"

    core_updates.trial_succeeded()
    assert core_updates.session_trial_version() is None
    assert core_updates.session_runtime().version == "1.2.3"
    record = core_updates.read_selection()
    assert (record.confirmed, record.previous, record.pending) == ("1.2.3", None, None)


def test_failed_trial_restores_confirmed_and_rollback_skips_it(tmp_path, monkeypatch):
    install = _frozen(monkeypatch, tmp_path)
    _runtime(tmp_path / "local", "1.0.0")
    _runtime(tmp_path / "local", "1.2.3")
    core_updates.write_selection(
        core_updates.CoreSelection(confirmed="1.0.0", previous="1.2.3", pending="1.2.3")
    )
    assert core_updates.session_runtime().version == "1.2.3"

    choice = core_updates.trial_failed("handshake mismatch")
    assert (choice.origin, choice.version, choice.fallback_from) == (
        "builtin",
        "1.0.0",
        "1.2.3",
    )
    record = core_updates.read_selection()
    assert record.confirmed == "1.0.0"
    assert [item.version for item in record.failed] == ["1.2.3"]

    service = core_updates.CoreUpdateService(
        app_dir=tmp_path / "local", install_root=install
    )
    with pytest.raises(core_updates.CoreUpdateError):
        service.rollback()
    assert core_updates.read_selection() == record


def test_a_stale_trial_failure_does_not_clear_another_choice(tmp_path, monkeypatch):
    _frozen(monkeypatch, tmp_path)
    _runtime(tmp_path / "local", "1.2.3")
    _runtime(tmp_path / "local", "2.0.0")
    core_updates.write_selection(core_updates.CoreSelection(pending="1.2.3"))
    core_updates.session_runtime()

    # Another instance installs 2.0.0 while this one is still starting 1.2.3.
    core_updates.write_selection(core_updates.CoreSelection(pending="2.0.0"))
    choice = core_updates.trial_failed("boom")
    record = core_updates.read_selection()
    assert record.pending == "2.0.0"
    assert record.confirmed is None
    assert (choice.origin, choice.fallback_from) == ("builtin", "1.2.3")


def test_install_only_schedules_a_pending_version(tmp_path, make_windows_core_release):
    release = make_windows_core_release()
    install = tmp_path / "install"
    _write_identity(install / "core", "1.0.0")
    service = core_updates.CoreUpdateService(
        app_dir=tmp_path / "local",
        install_root=install,
        fetch=lambda url: release.files[url.rsplit("/", 1)[-1]],
    )
    state = asyncio.run(service.install("1.2.3"))
    assert state.confirmed is None
    assert state.pending == "1.2.3"
    assert service.state(list_installed=True).installed_versions == ("1.2.3",)


def _broken_update(*args, **kwargs):
    raise OSError("disk full")


def test_a_trial_record_failure_still_restores_the_session(tmp_path, monkeypatch):
    _frozen(monkeypatch, tmp_path)
    _runtime(tmp_path / "local", "1.2.3")
    core_updates.write_selection(core_updates.CoreSelection(pending="1.2.3"))
    assert core_updates.session_runtime().version == "1.2.3"

    monkeypatch.setattr(core_updates, "_update_selection", _broken_update)
    choice = core_updates.trial_failed("boom")
    assert (choice.origin, choice.recorded) == ("builtin", False)
    assert core_updates.session_runtime() is choice
    # The record could not be written, so the next start still sees pending.
    assert core_updates.read_selection().pending == "1.2.3"


def test_a_trial_promotion_failure_does_not_block_the_model_config(
    tmp_path, monkeypatch
):
    _frozen(monkeypatch, tmp_path)
    _runtime(tmp_path / "local", "1.2.3")
    core_updates.write_selection(core_updates.CoreSelection(pending="1.2.3"))
    client = _client(tmp_path)
    manager = _FakeManager(core_version="1.2.3")
    client.manager = manager

    monkeypatch.setattr(core_updates, "_update_selection", _broken_update)
    assert asyncio.run(client._start_core(dict(FIELDS))) is True
    assert manager.calls[-1][0] == "config"
    assert core_updates.session_runtime().recorded is False


def test_rollback_requires_the_executable_and_its_identity(tmp_path):
    app = tmp_path / "local"
    install = tmp_path / "install"
    _write_identity(install / "core", "1.0.0")
    service = core_updates.CoreUpdateService(app_dir=app, install_root=install)
    path = core_updates.selection_path(app)
    core_updates.write_selection(
        core_updates.CoreSelection(confirmed="1.2.3", previous="1.1.0"), path
    )

    directory = core_updates.versions_dir(app) / "1.1.0"
    directory.mkdir(parents=True)
    with pytest.raises(core_updates.CoreUpdateError):
        service.rollback()
    assert core_updates.read_selection(path).confirmed == "1.2.3"

    (directory / core_updates.WINDOWS_ENTRYPOINT).write_bytes(b"MZ")
    _write_identity(directory, "9.9.9")
    with pytest.raises(core_updates.CoreUpdateError):
        service.rollback()
    assert core_updates.read_selection(path).confirmed == "1.2.3"

    _write_identity(directory, "1.1.0")
    state = service.rollback()
    assert state.pending == "1.1.0"
    assert state.confirmed == "1.2.3"
    assert core_updates.read_selection(path).previous == "1.1.0"


def test_start_core_trials_once_then_reuses_the_session_choice(tmp_path, monkeypatch):
    _frozen(monkeypatch, tmp_path)
    executable = _runtime(tmp_path / "local", "1.2.3")
    core_updates.write_selection(core_updates.CoreSelection(pending="1.2.3"))
    client = _client(tmp_path)
    manager = _FakeManager(core_version="1.2.3")
    client.manager = manager

    assert asyncio.run(client._start_core(dict(FIELDS))) is True
    assert manager.calls[0] == ("start", {}, (str(executable),))
    assert manager.calls[1][0] == "config"
    assert core_updates.session_trial_version() is None
    assert core_updates.read_selection().confirmed == "1.2.3"

    manager.running = False
    manager.calls.clear()
    assert asyncio.run(client._start_core(dict(FIELDS))) is True
    assert manager.calls == [("start", FIELDS, (str(executable),))]


def test_trial_cannot_drop_the_published_dictionary(tmp_path, monkeypatch):
    _frozen(monkeypatch, tmp_path)
    _runtime(tmp_path / "local", "1.2.3")
    core_updates.write_selection(core_updates.CoreSelection(pending="1.2.3"))
    client = _client(tmp_path)
    data = client.bootstrap.data_dir
    revision = data / "revisions" / "active"
    revision.mkdir(parents=True)
    (revision / "knowledge.db").touch()
    pointer = data / "active.json"
    empty = core_updates.ReadinessFloor(False, False)
    pointer.write_text("{", encoding="utf-8")
    assert core_updates.readiness_floor(data) == empty
    pointer.write_text(json.dumps({
        "format": 1, "revision": "active", "terms": True, "knowledge": True,
    }), encoding="utf-8")
    assert core_updates.readiness_floor(data) == empty
    (revision / "terms.db").touch()
    assert core_updates.readiness_floor(data) == core_updates.ReadinessFloor(True, True)

    manager = _FakeManager(core_version="1.2.3", terms_ready=False, knowledge_ready=False)
    client.manager = manager
    assert asyncio.run(client._start_core(dict(FIELDS))) is True
    assert [call[0] for call in manager.calls] == ["start", "stop", "start"]
    assert manager.calls[-1] == ("start", FIELDS, None)
    assert core_updates.session_runtime().fallback_from == "1.2.3"
    assert core_updates.read_selection().pending is None
    assert core_updates.read_selection().confirmed != "1.2.3"


def test_start_core_falls_back_and_records_the_failure(tmp_path, monkeypatch):
    _frozen(monkeypatch, tmp_path)
    _runtime(tmp_path / "local", "1.0.0")
    _runtime(tmp_path / "local", "1.2.3")
    core_updates.write_selection(
        core_updates.CoreSelection(confirmed="1.0.0", pending="1.2.3")
    )
    client = _client(tmp_path)
    manager = _FakeManager(core_version="9.9.9")
    client.manager = manager

    assert asyncio.run(client._start_core(dict(FIELDS))) is True
    assert [call[0] for call in manager.calls] == ["start", "stop", "start"]
    assert manager.calls[0][1] == {}
    assert manager.calls[2][1] == FIELDS
    assert manager.calls[2][2] is None
    assert core_updates.session_runtime().fallback_from == "1.2.3"
    record = core_updates.read_selection()
    assert record.pending is None
    assert record.confirmed == "1.0.0"


@pytest.mark.parametrize("success", [True, False])
def test_gui_upgrade_includes_pending_core(tmp_path, monkeypatch, success):
    install = _frozen(monkeypatch, tmp_path, "1.2.3")
    bundled = install / "core" / core_updates.WINDOWS_ENTRYPOINT
    bundled.write_bytes(b"MZ")
    _runtime(tmp_path / "local", "1.0.0")
    _runtime(tmp_path / "local", "1.2.3")
    core_updates.write_selection(core_updates.CoreSelection(confirmed="1.0.0", pending="1.2.3"))

    assert core_updates.session_runtime().executable == bundled
    assert core_updates.session_trial_version() == "1.2.3"
    client = _client(tmp_path)
    manager = _FakeManager(core_version="1.2.3" if success else "9.9.9")
    client.manager = manager
    assert asyncio.run(client._start_core(dict(FIELDS))) is True
    assert manager.calls[0] == ("start", {}, None)
    if success:
        assert core_updates.read_selection().previous == "1.0.0"
    else:
        assert manager.calls[-1] == ("start", FIELDS, (str(core_updates.runtime_executable("1.0.0")),))
    record = core_updates.read_selection()
    assert record.pending is None
    assert record.confirmed == ("1.2.3" if success else "1.0.0")


def test_failed_bundled_trial_never_restarts_itself_with_settings(tmp_path, monkeypatch):
    install = _frozen(monkeypatch, tmp_path, "1.2.3")
    (install / "core" / core_updates.WINDOWS_ENTRYPOINT).write_bytes(b"MZ")
    core_updates.write_selection(core_updates.CoreSelection(pending="1.2.3"))
    client = _client(tmp_path)
    manager = _FakeManager(core_version="9.9.9")
    client.manager = manager
    for _ in range(2):
        with pytest.raises(CoreManagerError, match="not the selected version"):
            asyncio.run(client._start_core(dict(FIELDS)))
    assert [call for call in manager.calls if call[0] == "start"] == [("start", {}, None)] * 2
    assert core_updates.read_selection().pending == "1.2.3"


def test_reuse_compares_installed_manifest_to_release(tmp_path, make_windows_core_release):
    release = make_windows_core_release()
    install = tmp_path / "install"
    app = tmp_path / "local"
    _write_identity(install / "core", "1.0.0")
    fetched = []

    def fetch(url):
        fetched.append(url.rsplit("/", 1)[-1])
        return release.fetch(url)

    service = core_updates.CoreUpdateService(app_dir=app, install_root=install, fetch=fetch)
    asyncio.run(service.install("1.2.3"))
    service.restore_builtin()
    fetched.clear()
    assert asyncio.run(service.install("1.2.3")).pending == "1.2.3"
    assert fetched == ["release-manifest.json"]
    before = service.restore_builtin()
    manifest = core_updates.runtime_executable("1.2.3", app).parent / core_updates.INNER_MANIFEST_NAME
    stale = json.loads(manifest.read_bytes())
    stale["source_commit"] = "0" * 40
    manifest.write_text(json.dumps(stale), encoding="utf-8")
    with pytest.raises(core_updates.CoreUpdateError, match="manifest differs"):
        asyncio.run(service.install("1.2.3"))
    assert service.selection() == before
    assert fetched == ["release-manifest.json"] * 2


def test_settings_use_one_selection_even_when_another_instance_changes_it(tmp_path, monkeypatch):
    _frozen(monkeypatch, tmp_path)
    _runtime(tmp_path / "local", "1.2.3")
    chosen = core_updates.CoreSelection(pending="1.2.3")
    reads = iter((chosen, core_updates.CoreSelection()))
    monkeypatch.setattr(core_updates, "read_selection", lambda path: next(reads))
    monkeypatch.setattr(core_updates, "installed_versions", lambda path: pytest.fail("no release list open"))
    state = core_updates.CoreUpdateService().state(list_installed=False)
    assert state.selection == chosen
    assert state.upcoming.version == chosen.pending
    assert state.upcoming.origin == "selected"


def _broken_downloads(monkeypatch, tmp_path, pending: str | None) -> list[tuple]:
    """A confirmed (and maybe pending) download beside a built-in 1.0.0."""
    install = _frozen(monkeypatch, tmp_path)
    (install / "core" / core_updates.WINDOWS_ENTRYPOINT).write_bytes(b"MZ")
    downloads = ["1.2.3"] + ([pending] if pending not in (None, "1.0.0") else [])
    commands = [(str(_runtime(tmp_path / "local", version)),) for version in downloads]
    core_updates.write_selection(core_updates.CoreSelection(confirmed="1.2.3", pending=pending))
    return commands


def _fallback_notice(client: ManagedClient) -> str:
    QApplication.instance() or QApplication([])
    host = QWidget()
    card = CoreSettings(client.bootstrap, host)
    return "" if card.notice.isHidden() else card.notice.text()


@pytest.mark.parametrize(("pending", "failed"), [(None, "1.2.3"), ("2.0.0", "2.0.0、1.2.3")])
def test_downloads_that_cannot_start_give_way_to_the_built_in(tmp_path, monkeypatch, pending, failed):
    broken = _broken_downloads(monkeypatch, tmp_path, pending)
    client = _client(tmp_path)
    client.manager = _FakeManager(core_version="1.0.0", broken=broken)

    assert asyncio.run(client._start_core(dict(FIELDS))) is True
    assert client.manager.calls[-1] == ("start", FIELDS, None)
    choice = core_updates.session_runtime()
    assert (choice.origin, choice.version, choice.fallback_from) == ("builtin", "1.0.0", failed)
    # The choice stays: a proven version can fail for a passing reason.
    assert core_updates.read_selection().confirmed == "1.2.3"
    assert _fallback_notice(client) == f"{failed} 启动失败，已自动回退到内置 Core。"


def test_a_handshake_alone_claims_no_fallback(tmp_path, monkeypatch):
    broken = _broken_downloads(monkeypatch, tmp_path, None)
    client = _client(tmp_path)
    client.manager = _FakeManager(core_version="1.0.0", broken=broken)
    asyncio.run(client._start_core(dict(FIELDS)))
    # The handshake is in, but the startup checks have not handed over a client.
    serving, client.manager.client = client.manager.client, None
    QApplication.instance() or QApplication([])
    host = QWidget()
    card = CoreSettings(client.bootstrap, host)
    assert card.notice.isHidden()

    client.manager.client = serving
    card.refresh_running()
    assert not card.notice.isHidden()
    assert card.notice.text() == "1.2.3 启动失败，已自动回退到内置 Core。"


@pytest.mark.parametrize(("pending", "starts"), [(None, 2), ("2.0.0", 3), ("1.0.0", 2)])
def test_no_fallback_is_claimed_when_nothing_starts(tmp_path, monkeypatch, pending, starts):
    broken = _broken_downloads(monkeypatch, tmp_path, pending)
    client = _client(tmp_path)
    client.manager = _FakeManager(core_version="1.0.0", broken=[*broken, None])

    with pytest.raises(ClientError) as caught:
        asyncio.run(client.connect())
    assert caught.value.code == ERROR_CORE_START_FAILED
    assert client.bootstrap.snapshot().error == caught.value.message
    assert [call[0] for call in client.manager.calls].count("start") == starts
    assert _fallback_notice(client) == ""
