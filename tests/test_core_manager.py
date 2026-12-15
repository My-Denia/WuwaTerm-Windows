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
import sys

import pytest

from wuwaterm_client.core_manager import (
    CoreIncompatibleError,
    CoreManager,
    CoreManagerError,
    CoreStartError,
)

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
            "core_version": "fake",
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
            startup_timeout=2.0,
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
    # No orphan: the stand-in process is gone.
    with pytest.raises(OSError):
        os.kill(document["pid"], 0)
