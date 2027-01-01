"""Tests for the managed Core launcher (``wuwaterm_client.core_manager``).

No real Core and no network: a tiny stand-in process speaks exactly the
handshake contract, so what is pinned here is the client's half - the launch
arguments, the stdin bootstrap (a session token that never touches argv or the
environment), handshake and version negotiation, and the cleanup that must
follow every failure.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from wuwaterm_client.core_manager import (
    CoreDataStatus,
    CoreIncompatibleError,
    CoreManager,
    CoreManagerError,
    CoreStartError,
    _bind_kill_on_close_job,
)
from wuwaterm_client.errors import ERROR_OFFLINE, ClientError

# argv[1:] are the arguments Core would receive; stdin carries one JSON line.
# The mode decides how the child misbehaves, and the record file is the only
# thing it writes.
_FAKE_CORE = r"""
import json, os, sys, time

record = os.environ["FAKE_CORE_RECORD"]
mode = os.environ.get("FAKE_CORE_MODE", "ok")
line = sys.stdin.readline()
try:
    bootstrap = json.loads(line)
except ValueError:
    bootstrap = None
token = str((bootstrap or {}).get("session_token") or "")
with open(record, "w", encoding="utf-8") as handle:
    json.dump(
        {
            "argv": sys.argv[1:],
            "bootstrap": bootstrap,
            "pid": os.getpid(),
            "token_in_environment": bool(token)
            and token in json.dumps(dict(os.environ)),
        },
        handle,
    )
if mode == "silent":
    time.sleep(120)
    raise SystemExit(0)
if mode == "exit-early":
    raise SystemExit(3)
print(
    json.dumps(
        {
            "ready": True,
            "host": "0.0.0.0" if mode == "bad-host" else "127.0.0.1",
            "port": int(os.environ.get("FAKE_CORE_PORT", "9")),
            "pid": os.getpid(),
            "core_version": "0.31.2" if mode == "old-core" else "fake",
            "api_version": "v1",
            "local_control_version": (
                "local-v0" if mode == "old-control" else "local-v1"
            ),
            "terms_ready": False,
            "knowledge_ready": False,
        }
    ),
    flush=True,
)
time.sleep(120)
"""


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
def test_windows_job_accepts_a_running_child() -> None:
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE,
    ) as child:
        try:
            assert _bind_kill_on_close_job(child.pid)
        finally:
            child.communicate(timeout=10)


def test_core_manager_launch_contract_and_failure_cleanup(tmp_path, monkeypatch) -> None:
    script = tmp_path / "fake_core.py"
    script.write_text(_FAKE_CORE, encoding="utf-8")
    record = tmp_path / "record.json"
    data_dir = tmp_path / "data"
    monkeypatch.setenv("FAKE_CORE_RECORD", str(record))
    # A port nothing listens on: the handshake is accepted, then the first
    # probe fails to connect, which is the failure this test cleans up after.
    monkeypatch.setenv("FAKE_CORE_PORT", "9")

    async def attempt(mode: str) -> tuple[CoreManager, CoreManagerError]:
        monkeypatch.setenv("FAKE_CORE_MODE", mode)
        manager = CoreManager(
            data_dir=data_dir,
            command=(sys.executable, str(script)),
            llm_config={"model": "verify-model"},
            provider_preset="deepseek",
            startup_timeout=0.1 if mode == "silent" else 2.0,
            shutdown_timeout=10.0,
        )
        try:
            await manager.start()
        except CoreManagerError as exc:
            return manager, exc
        raise AssertionError(f"{mode}: start unexpectedly succeeded")

    for mode, expected in (
        ("silent", CoreStartError),
        ("exit-early", CoreStartError),
        ("bad-host", CoreStartError),
        ("old-control", CoreIncompatibleError),
        ("ok", CoreStartError),
    ):
        manager, error = asyncio.run(attempt(mode))
        assert isinstance(error, expected), (mode, error)
        if mode == "silent":
            assert "did not report a listening port" in str(error)
        if mode == "ok":
            # A venv launcher PID mismatch must not pass as the expected
            # connection refusal after a successful handshake.
            assert "health probe" in str(error)
        # Every failure leaves no child behind and no half-running manager.
        assert not manager.running
        assert manager.exit_code is not None
        assert manager.handshake is None
        assert manager.client is None

    document = json.loads(record.read_text(encoding="utf-8"))
    argv = document["argv"]
    token = document["bootstrap"]["session_token"]
    assert len(token) == 64 and all(char in "0123456789abcdef" for char in token)
    # The credential travels on stdin only.
    assert token not in " ".join(argv)
    assert document["token_in_environment"] is False
    assert document["bootstrap"]["llm_config"] == {"model": "verify-model"}
    assert document["bootstrap"]["provider_preset"] == "deepseek"
    for flag in ("serve", "--local-managed", "--auth-stdin", "--parent-pid"):
        assert flag in argv
    assert argv[argv.index("--data-dir") + 1] == str(data_dir)
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    # The manager creates the data directory and writes nothing else in it.
    assert [entry.name for entry in data_dir.iterdir()] == []
    # A failed launch must leave no running child. Windows can retain
    # the process object after exit, and signal 0 is CTRL_C_EVENT, not a liveness probe.
    pid = document["pid"]
    if os.name == "nt":
        import _winapi

        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except OSError as exc:
            assert exc.winerror == 87  # ERROR_INVALID_PARAMETER: PID no longer exists
        else:
            try:
                assert _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0
            finally:
                _winapi.CloseHandle(handle)
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_old_managed_core_reports_upgrade_before_dictionary_setup(tmp_path, monkeypatch):
    from wuwaterm_client.config import ClientConfig
    from wuwaterm_client.errors import ERROR_UNSUPPORTED_CORE
    from wuwaterm_client.managed_client import ManagedClient, ManagedDictionary

    script = tmp_path / "fake_core.py"
    script.write_text(_FAKE_CORE, encoding="utf-8")
    monkeypatch.setenv("FAKE_CORE_MODE", "old-core")
    monkeypatch.setenv("FAKE_CORE_RECORD", str(tmp_path / "record.json"))
    feed = ManagedDictionary(data_dir=tmp_path / "data")
    client = ManagedClient(ClientConfig(), feed)
    client.manager = CoreManager(data_dir=feed.data_dir, command=(sys.executable, str(script)))

    async def exercise():
        try:
            with pytest.raises(ClientError) as caught:
                await client.connect()
            assert caught.value.code == ERROR_UNSUPPORTED_CORE
            assert "需要 Core 0.32.0 或更高版本" in caught.value.message
            assert feed.snapshot().error == caught.value.message
            assert not client.manager.running
            assert client.manager.data_status is None
        finally:
            await client.aclose()

    asyncio.run(exercise())


def test_exit_after_final_probe_is_not_a_successful_start(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    manager = CoreManager(data_dir=tmp_path, command=(sys.executable, "-c", "input()"))
    client = SimpleNamespace(aclose=AsyncMock())

    async def last_probe():
        await manager._process.wait()
        return client

    monkeypatch.setattr(manager, "_negotiate", last_probe)
    with pytest.raises(CoreStartError):
        asyncio.run(manager.start())
    client.aclose.assert_awaited_once()
    assert manager.client is None and not manager.running


def _status(revision: str | None, *, ready: bool = True) -> CoreDataStatus:
    return CoreDataStatus.from_json(
        {
            "state": "ready" if ready else "unready",
            "revision": revision,
            "terms_ready": ready,
            "knowledge_ready": ready,
            "updating": False,
        }
    )


class _ControlRecord:
    """A stand-in for the managed ApiClient: records the control requests."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict | None]] = []
        self.refuse_update = False

    async def _request(self, method: str, url: str, **kwargs):
        self.requests.append((method, url, kwargs.get("json")))
        if self.refuse_update and url.endswith("/data/update"):
            raise ClientError("invalid_request", status_code=409)
        return object()


def test_cleanup_protection_is_opt_in_and_merges_the_active_revision() -> None:
    """Core deletes nothing without an explicit list; an explicit one is merged.

    ``protected_revisions=None`` is Core's fail-safe (no cleanup), so the
    client must omit the field rather than send an empty or active-only list,
    which would opt into deleting every unregistered rollback revision. When
    the caller does opt in, the active revision and the registered ones are
    added to what it asked for.
    """
    manager = CoreManager(data_dir="unused")
    control = _ControlRecord()
    manager._client = control
    manager._process = SimpleNamespace(returncode=None)
    manager._data_status = _status("dir-active")
    manager.protect_revision("rollback-1")

    async def scenario() -> tuple[bool, bool, bool]:
        plain = await manager.request_dictionary_update()
        explicit = await manager.request_dictionary_update(
            protected_revisions=["builtin"]
        )
        control.refuse_update = True
        busy = await manager.request_dictionary_update(force=True)
        return plain, busy, explicit

    plain, busy, explicit = asyncio.run(scenario())
    assert (plain, busy, explicit) == (True, False, True)
    first, second, third = control.requests
    assert first == ("POST", "/v1/local/data/update", {"force": False})
    assert second[2]["protected_revisions"] == [
        "builtin",
        "dir-active",
        "rollback-1",
    ]
    assert third[2] == {"force": True}


class _DictionaryRecord:
    """The dictionary half of ApiClient, as CoreManager publishes to it."""

    def __init__(self, *, fail_identity: bool = False) -> None:
        self.ready = True
        self.revision: str | None = None
        self.identity_requests = 0
        self.fail_identity = fail_identity
        self._digests = ["a" * 64, "b" * 64, "c" * 64]

    def set_dictionary_ready(self, ready: bool) -> None:
        self.ready = ready

    def invalidate_dictionary_revision(self) -> None:
        self.revision = None

    async def get_dictionary(self):
        self.identity_requests += 1
        if self.fail_identity:
            raise ClientError(ERROR_OFFLINE)
        index = min(self.identity_requests - 1, len(self._digests) - 1)
        self.revision = self._digests[index]
        return SimpleNamespace(revision=self.revision)


def test_data_generation_owns_the_content_revision() -> None:
    """A directory revision name never becomes the cached content digest.

    ``/v1/local/data/status`` names the active revision's directory while
    ``/v1/dictionary`` returns a content digest. They are different
    namespaces: the digest is read once per directory generation, cleared
    when the generation changes or the dictionary stops being readable, and
    a failed identity read leaves it unknown instead of keeping the old one.
    """
    manager = CoreManager(data_dir="unused")
    record = _DictionaryRecord()

    async def scenario() -> None:
        await manager._adopt_data_status(record, _status("dir-1"))
        assert (record.ready, record.revision) == (True, "a" * 64)
        # The same generation is not asked again.
        await manager._adopt_data_status(record, _status("dir-1"))
        assert record.identity_requests == 1
        # A new directory generation drops the old digest and reads once.
        await manager._adopt_data_status(record, _status("dir-2"))
        assert (record.revision, record.identity_requests) == ("b" * 64, 2)
        # Unreadable: no digest survives, and no identity request is made.
        await manager._adopt_data_status(record, _status("dir-2", ready=False))
        assert (record.ready, record.revision) == (False, None)
        assert record.identity_requests == 2
        # Ready again for the same directory: one read, not a directory name.
        await manager._adopt_data_status(record, _status("dir-2"))
        assert (record.revision, record.identity_requests) == ("c" * 64, 3)

        failing = _DictionaryRecord(fail_identity=True)
        failing.revision = "a" * 64
        await manager._adopt_data_status(failing, _status("dir-3"))
        # Never the previous generation's digest when the read failed.
        assert failing.revision is None
        assert failing.identity_requests == 1

    asyncio.run(scenario())


def test_data_status_parses_optional_data_current() -> None:
    base = {
        "state": "ready",
        "revision": "rev-1",
        "terms_ready": True,
        "knowledge_ready": True,
        "updating": False,
    }
    assert CoreDataStatus.from_json(base).data_current is None
    assert CoreDataStatus.from_json({**base, "data_current": True}).data_current is True
    assert CoreDataStatus.from_json({**base, "data_current": False}).data_current is False
    with pytest.raises(ValueError, match="data_current"):
        CoreDataStatus.from_json({**base, "data_current": "false"})


def test_unresponsive_client_and_child_do_not_hold_close(tmp_path, caplog):
    async def scenario():
        manager = CoreManager(data_dir=tmp_path, shutdown_timeout=0.01)
        stalled = asyncio.Event()
        calls = []

        async def shutdown(*_args):
            raise OSError

        manager._client = SimpleNamespace(_request=shutdown, aclose=stalled.wait)
        manager._process = SimpleNamespace(
            stdin=None, returncode=None, wait=stalled.wait,
            terminate=lambda: calls.append("terminate"), kill=lambda: calls.append("kill"),
        )
        await asyncio.wait_for(manager.stop(), 2)
        assert calls == ["terminate", "kill"] and manager.running
        assert "client did not close" in caplog.text and "after kill" in caplog.text

    asyncio.run(scenario())
