"""Managed Core child process lifecycle and ``/v1/local/*`` control surface.

Launches ``wuwaterm-core serve --local-managed`` on loopback, hands it a
per-session bearer token on stdin, negotiates API and local-control versions,
and drives control calls over the same authenticated :class:`ApiClient`.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import secrets
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .api import SUPPORTED_API_VERSIONS, ApiClient, core_version_too_old
from .config import app_data_dir
from .errors import ERROR_CANCELLED, ERROR_RATE_LIMITED, ERROR_UNKNOWN, ERROR_UNSUPPORTED_CORE, ClientError

_LOG = logging.getLogger(__name__)

LOCAL_CONTROL_VERSION = "local-v1"
LOCAL_BEARER_PREFIX = "wtd1.local."
SESSION_TOKEN_HEX_CHARS = 64
CORE_DATA_DIR_NAME = "data"
CORE_DIR_NAME = "core"
CORE_EXECUTABLE_NAME = "wuwaterm-core.exe" if os.name == "nt" else "wuwaterm-core"
CORE_EXECUTABLE_ENV = "WUWATERM_CORE_EXECUTABLE"

DEFAULT_STARTUP_TIMEOUT = 60.0
DEFAULT_SHUTDOWN_TIMEOUT = 15.0
HANDSHAKE_MAX_CHARS = 64 * 1024
STDERR_KEEP_CHARS = 16 * 1024
_MAX_VERSION_CHARS = 64
_MAX_REVISION_CHARS = 128
_MAX_STATE_CHARS = 64
_MAX_ERROR_CHARS = 300
_MAX_REQUEST_ID_CHARS = 256
DATA_POLL_SECONDS = 1.0
MIN_DATA_POLL_SECONDS = 1.0
RATE_LIMIT_BACKOFF_SECONDS = 2.0
DEFAULT_DATA_SETTLE_TIMEOUT = 900.0

_WIN32_JOB: Any = None


class CoreManagerError(RuntimeError):
    """The managed Core cannot do what was asked, with a bounded reason."""


class CoreUnavailableError(CoreManagerError):
    """No managed Core is available for direct mode."""


class CoreStartError(CoreManagerError):
    """The child started but never became a usable managed Core."""


class CoreIncompatibleError(CoreStartError):
    """The child speaks a different API or control-surface version."""


class CoreTooOldError(CoreIncompatibleError):
    """The managed runtime predates the supported Core release."""


# -- Runtime & data discovery ----------------------------------------------


def bundled_core_executable() -> Path | None:
    candidate = Path(sys.executable).resolve().parent / CORE_DIR_NAME / CORE_EXECUTABLE_NAME
    return candidate if candidate.is_file() else None


def _has_managed_entry_point() -> bool:
    try:
        return importlib.util.find_spec("wuwaterm.core_cli") is not None
    except (ImportError, ValueError):
        return False


def managed_core_command() -> tuple[str, ...] | None:
    """Resolve the argv prefix for Core: env override, bundled binary, or unfrozen ``-m``."""
    if override := os.environ.get(CORE_EXECUTABLE_ENV, "").strip():
        return (override,)
    if (bundled := bundled_core_executable()) is not None:
        return (str(bundled),)
    if getattr(sys, "frozen", False) or not _has_managed_entry_point():
        return None
    return (sys.executable, "-m", "wuwaterm.core_cli")


def managed_core_data_dir() -> Path:
    return app_data_dir() / CORE_DATA_DIR_NAME


# -- Wire document validation ----------------------------------------------


def _bounded_text(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"{name} is not a bounded non-empty string")
    return value


def _optional_text(value: object, name: str, limit: int) -> str | None:
    return None if value is None else _bounded_text(value, name, limit)


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} is not a boolean")
    return value


def _schema_version(value: object, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} is not a version")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise ValueError(f"{name} is not a version")


@dataclass(frozen=True)
class CoreHandshake:
    """The one JSON line Core prints on stdout once it is listening."""

    host: str
    port: int
    pid: int
    core_version: str
    api_version: str
    local_control_version: str
    terms_ready: bool
    knowledge_ready: bool

    @classmethod
    def from_line(cls, line: str) -> CoreHandshake:
        text = line.strip()
        if not text or len(text) > HANDSHAKE_MAX_CHARS:
            raise ValueError("the handshake line is empty or too long")
        try:
            payload = json.loads(text)
        except ValueError:
            raise ValueError("the handshake is not JSON") from None
        if not isinstance(payload, dict):
            raise ValueError("the handshake is not a JSON object")
        host = _bounded_text(payload.get("host"), "host", 64)
        if host != "127.0.0.1":
            raise ValueError("the handshake host is not loopback")
        port = payload.get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("the handshake port is not a usable port")
        pid = payload.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError("the handshake pid is not a process id")
        if payload.get("ready") is not True:
            raise ValueError("the handshake does not report a listening server")
        return cls(
            host=host,
            port=port,
            pid=pid,
            core_version=_bounded_text(payload.get("core_version"), "core_version", _MAX_VERSION_CHARS),
            api_version=_bounded_text(payload.get("api_version"), "api_version", _MAX_VERSION_CHARS),
            local_control_version=_bounded_text(
                payload.get("local_control_version"), "local_control_version", _MAX_VERSION_CHARS
            ),
            terms_ready=_strict_bool(payload.get("terms_ready"), "terms_ready"),
            knowledge_ready=_strict_bool(payload.get("knowledge_ready"), "knowledge_ready"),
        )


@dataclass(frozen=True)
class CoreDataStatus:
    """Validated ``GET /v1/local/data/status`` document."""

    state: str
    revision: str | None
    terms_ready: bool
    knowledge_ready: bool
    updating: bool
    error: str | None = None
    progress: Mapping[str, Any] | None = None
    source_game_version: str | None = None
    pinned_commit: str | None = None
    terms_schema_version: int | None = None
    min_readable_terms_schema: int | None = None
    request_id: str | None = None
    data_current: bool | None = None

    @property
    def is_ready(self) -> bool:
        return self.terms_ready

    @property
    def bootstrap_required(self) -> bool:
        return not self.terms_ready

    @classmethod
    def from_json(cls, payload: object) -> CoreDataStatus:
        if not isinstance(payload, Mapping):
            raise ValueError("the data status is not an object")
        progress = payload.get("progress")
        if progress is not None and not isinstance(progress, Mapping):
            raise ValueError("the data status progress is not an object")
        raw_current = payload.get("data_current")
        return cls(
            state=_bounded_text(payload.get("state"), "state", _MAX_STATE_CHARS),
            revision=_optional_text(payload.get("revision"), "revision", _MAX_REVISION_CHARS),
            terms_ready=_strict_bool(payload.get("terms_ready"), "terms_ready"),
            knowledge_ready=_strict_bool(payload.get("knowledge_ready"), "knowledge_ready"),
            updating=_strict_bool(payload.get("updating"), "updating"),
            error=_optional_text(payload.get("error"), "error", _MAX_ERROR_CHARS),
            progress=dict(progress) if isinstance(progress, Mapping) else None,
            source_game_version=_optional_text(
                payload.get("source_game_version"), "source_game_version", _MAX_VERSION_CHARS
            ),
            pinned_commit=_optional_text(payload.get("pinned_commit"), "pinned_commit", 64),
            terms_schema_version=_schema_version(payload.get("terms_schema_version"), "terms_schema_version"),
            min_readable_terms_schema=_schema_version(
                payload.get("min_readable_terms_schema"), "min_readable_terms_schema"
            ),
            request_id=_optional_text(payload.get("request_id"), "request_id", _MAX_REQUEST_ID_CHARS),
            data_current=None if raw_current is None else _strict_bool(raw_current, "data_current"),
        )


def _valid_revision_name(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > _MAX_REVISION_CHARS:
        return False
    if value in (".", "..") or value != value.strip():
        return False
    return all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in value)


# -- Process supervision ---------------------------------------------------


@dataclass(frozen=True)
class ManagedCoreState:
    """Immutable view of the manager for UI and tests."""

    running: bool
    unavailable_reason: str | None
    core_version: str | None = None
    api_version: str | None = None
    local_control_version: str | None = None
    terms_ready: bool = False
    knowledge_ready: bool = False
    revision: str | None = None
    state: str | None = None
    updating: bool = False
    capabilities: frozenset[str] = frozenset()


def _bind_kill_on_close_job(pid: int) -> bool:
    """Assign ``pid`` to a Windows job with ``KILL_ON_JOB_CLOSE`` (best effort)."""
    if os.name != "nt":
        return False
    global _WIN32_JOB
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, argtypes, restype in (
            ("CreateJobObjectW", [wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
            ("SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD], wintypes.BOOL),
            ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ):
            fn = getattr(kernel32, name)
            fn.argtypes = argtypes
            fn.restype = restype

        class _BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class _ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimits),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job = _WIN32_JOB
        if job is None:
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return False
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                kernel32.CloseHandle(job)
                return False
            _WIN32_JOB = job
        process = kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process:
            return False
        try:
            return bool(kernel32.AssignProcessToJobObject(job, process))
        finally:
            kernel32.CloseHandle(process)
    except Exception:  # noqa: BLE001 - parent-pid watch is the fallback
        return False


class CoreManager:
    """Own one managed Core child process and the client that talks to it."""

    def __init__(
        self,
        *,
        data_dir: str | Path | None = None,
        command: Sequence[str] | None = None,
        llm_config: Mapping[str, Any] | None = None,
        provider_preset: str | None = None,
        request_timeout: float = 10.0,
        translate_timeout: float | None = None,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
        shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT,
        on_exit: Callable[[], None] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir is not None else managed_core_data_dir()
        self._command = tuple(command) if command is not None else None
        self._llm_config = dict(llm_config or {})
        self._provider_preset = provider_preset
        self._request_timeout = request_timeout
        self._translate_timeout = translate_timeout
        self._startup_timeout = startup_timeout
        self._shutdown_timeout = shutdown_timeout
        self._on_exit = on_exit
        self.first_spawn = asyncio.Event()
        self._process: asyncio.subprocess.Process | None = None
        self._client: ApiClient | None = None
        self._handshake: CoreHandshake | None = None
        self._data_status: CoreDataStatus | None = None
        self._stderr_tail: list[str] = []
        self._stderr_task: asyncio.Task | None = None
        self._stdout_task: asyncio.Task | None = None
        self._exit_task: asyncio.Task | None = None
        self._exit_code: int | None = None
        self._stopping = False
        self._session_token: str | None = None
        self._protected: set[str] = set()

    # -- Facts -------------------------------------------------------------

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def client(self) -> ApiClient | None:
        return self._client

    @property
    def handshake(self) -> CoreHandshake | None:
        return self._handshake

    @property
    def capabilities(self) -> frozenset[str]:
        return self._client.capabilities if self._client is not None and self.running else frozenset()

    @property
    def data_status(self) -> CoreDataStatus | None:
        return self._data_status if self.running else None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def exit_code(self) -> int | None:
        if self._process is not None and self._process.returncode is not None:
            return self._process.returncode
        return self._exit_code

    @property
    def stderr_tail(self) -> str:
        return "".join(self._stderr_tail)[-STDERR_KEEP_CHARS:]

    @property
    def unavailable_reason(self) -> str | None:
        if self._command is None and managed_core_command() is None:
            return "this build has no managed Core runtime"
        return None

    def state(self) -> ManagedCoreState:
        running = self.running
        status = self._data_status if running else None
        handshake = self._handshake if running else None
        return ManagedCoreState(
            running=running,
            unavailable_reason=self.unavailable_reason,
            core_version=handshake.core_version if handshake else None,
            api_version=handshake.api_version if handshake else None,
            local_control_version=handshake.local_control_version if handshake else None,
            terms_ready=bool(status and status.terms_ready),
            knowledge_ready=bool(status and status.knowledge_ready),
            revision=status.revision if status else None,
            state=status.state if status else None,
            updating=bool(status and status.updating),
            capabilities=self.capabilities,
        )

    # -- Revision protection ----------------------------------------------

    def protect_revision(self, revision: str | None) -> None:
        if revision is None:
            return
        if not _valid_revision_name(revision):
            raise ValueError("revision is not a plain revision name")
        self._protected.add(revision)

    def protected_revisions(self) -> tuple[str, ...]:
        active = self.data_status.revision if self.data_status else None
        names = set(self._protected)
        if active:
            names.add(active)
        return tuple(sorted(names))

    # -- Start -------------------------------------------------------------

    async def start(
        self,
        *,
        llm_config: Mapping[str, Any] | None = None,
        command: Sequence[str] | None = None,
    ) -> ApiClient:
        """Launch Core, negotiate, and return the bound :class:`ApiClient`."""
        if self.running:
            raise CoreManagerError("the managed Core is already running")
        if self._client is not None or self._process is not None:
            await self.stop()
        resolved = tuple(command) if command is not None else (self._command or managed_core_command())
        if resolved is None:
            raise CoreUnavailableError("this build has no managed Core runtime")
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CoreManagerError("the Core data directory is not usable") from exc
        if llm_config is not None:
            self._llm_config = dict(llm_config)
            self._provider_preset = self._llm_config.pop("provider_preset", None)
        self._stopping = False
        self._stderr_tail.clear()
        self._exit_code = None
        self._handshake = None
        self._data_status = None
        try:
            await self._spawn(resolved)
            client = await self._negotiate()
            if not self.running:
                await client.aclose()
                raise CoreStartError("the managed Core exited during negotiation")
        except BaseException as exc:
            with contextlib.suppress(BaseException):
                await self._terminate()
            if isinstance(exc, (CoreManagerError, asyncio.CancelledError)):
                raise
            raise CoreStartError(f"managed Core did not become usable ({type(exc).__name__})") from exc
        self._client = client
        return client

    async def _spawn(self, command: Sequence[str]) -> None:
        argv = [
            *command,
            "serve",
            "--local-managed",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--data-dir",
            str(self._data_dir),
            "--auth-stdin",
            "--parent-pid",
            str(os.getpid()),
        ]
        env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        creationflags = 0
        if os.name == "nt":
            if (
                not getattr(sys, "frozen", False)
                and argv[0] == sys.executable
                and sys.executable != sys._base_executable
            ):
                argv[0] = sys._base_executable
                env["__PYVENV_LAUNCHER__"] = sys.executable
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._data_dir),
            limit=HANDSHAKE_MAX_CHARS,
            creationflags=creationflags,
            env=env,
        )
        process = self._process
        _bind_kill_on_close_job(process.pid)
        self._stderr_task = asyncio.create_task(self._drain_stderr(process))
        self._exit_task = asyncio.create_task(self._watch_exit(process))
        token = secrets.token_hex(SESSION_TOKEN_HEX_CHARS // 2)
        self._session_token = token
        bootstrap: dict[str, Any] = {"session_token": token}
        if self._llm_config:
            bootstrap["llm_config"] = self._llm_config
        if self._provider_preset:
            bootstrap["provider_preset"] = self._provider_preset
        await self._write_bootstrap(process, bootstrap)
        self.first_spawn.set()

    @staticmethod
    async def _write_bootstrap(
        process: asyncio.subprocess.Process, bootstrap: Mapping[str, Any]
    ) -> None:
        if process.stdin is None:  # pragma: no cover
            raise CoreStartError("the managed Core has no stdin")
        try:
            process.stdin.write((json.dumps(bootstrap, sort_keys=True) + "\n").encode("utf-8"))
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise CoreStartError("the managed Core exited before its bootstrap") from None

    async def _read_handshake(self, process: asyncio.subprocess.Process) -> CoreHandshake:
        if process.stdout is None:  # pragma: no cover
            raise CoreStartError("the managed Core has no stdout")
        try:
            raw = await asyncio.wait_for(process.stdout.readline(), self._startup_timeout)
        except asyncio.TimeoutError:
            raise CoreStartError("the managed Core did not report a listening port") from None
        except ValueError:
            raise CoreStartError("the managed Core handshake line is too long") from None
        if not raw:
            raise CoreStartError("the managed Core exited before its handshake")
        self._stdout_task = asyncio.create_task(self._drain_stdout(process))
        try:
            return CoreHandshake.from_line(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise CoreStartError("the managed Core handshake is not usable") from None

    async def _negotiate(self) -> ApiClient:
        if self._process is None:  # pragma: no cover
            raise CoreStartError("the managed Core is not running")
        handshake = await self._read_handshake(self._process)
        if handshake.pid != self._process.pid:
            raise CoreIncompatibleError("the managed Core handshake names another process")
        if core_version_too_old(handshake.core_version):
            raise CoreTooOldError("the managed Core needs an upgrade")
        if handshake.api_version not in SUPPORTED_API_VERSIONS:
            raise CoreIncompatibleError("the managed Core speaks another API version")
        if handshake.local_control_version != LOCAL_CONTROL_VERSION:
            raise CoreIncompatibleError("the managed Core speaks another local control version")
        self._handshake = handshake
        client = ApiClient(
            f"http://{handshake.host}:{handshake.port}",
            token_provider=self._bearer,
            timeout=self._request_timeout,
            translate_timeout=self._translate_timeout,
        )
        try:
            async def checked(label: str, call):
                try:
                    return await call
                except ClientError as exc:
                    if exc.code == ERROR_UNSUPPORTED_CORE:
                        raise CoreTooOldError("the managed Core needs an upgrade") from None
                    raise CoreStartError(f"the managed Core refused the {label} probe ({exc.code})") from None

            if not await checked("health", self._local_health(client)):
                raise CoreStartError("the managed Core is not serving")
            status = await checked("data status", self._fetch_data_status(client))
            if status.terms_ready:
                if not await checked("readiness", self._local_readiness(client)):
                    raise CoreStartError("the managed Core cannot serve its active dictionary")
                meta = await checked("meta", client.get_meta())
                if meta.api_version not in SUPPORTED_API_VERSIONS:
                    raise CoreIncompatibleError("the managed Core reports another API version")
            await checked("capabilities", client.get_capabilities())
            await self._adopt_data_status(client, status)
        except BaseException:
            with contextlib.suppress(Exception):
                await client.aclose()
            raise
        return client

    def _bearer(self, origin: str | None = None) -> str | None:
        return f"{LOCAL_BEARER_PREFIX}{self._session_token}" if self._session_token else None

    # -- Supervision -------------------------------------------------------

    async def _drain_stderr(self, process: asyncio.subprocess.Process) -> None:
        if process.stderr is None:  # pragma: no cover
            return
        kept = 0
        while chunk := await process.stderr.read(4096):
            text = chunk.decode("utf-8", "replace")
            self._stderr_tail.append(text)
            kept += len(text)
            while kept > STDERR_KEEP_CHARS and len(self._stderr_tail) > 1:
                kept -= len(self._stderr_tail.pop(0))

    async def _drain_stdout(self, process: asyncio.subprocess.Process) -> None:
        if process.stdout is None:  # pragma: no cover
            return
        while await process.stdout.read(4096):
            pass

    async def _watch_exit(self, process: asyncio.subprocess.Process) -> None:
        self._exit_code = await process.wait()
        if self._stopping:
            return
        self._handshake = None
        self._data_status = None
        if self._client is not None:
            self._client.set_dictionary_ready(False)
            if self._on_exit is not None:
                self._on_exit()

    # -- Control operations ------------------------------------------------

    def _require_client(self) -> ApiClient:
        if self._client is None or not self.running:
            raise CoreManagerError("the managed Core is not running")
        return self._client

    async def _local_health(self, client: ApiClient) -> bool:
        body = await client._request_json("GET", "/healthz")
        return isinstance(body, Mapping) and body.get("status") == "ok"

    async def _local_readiness(self, client: ApiClient) -> bool:
        try:
            body = await client._request_json("GET", "/readyz")
        except ClientError as exc:
            if exc.status_code == 503:
                return False
            raise
        return isinstance(body, Mapping) and body.get("status") == "ready"

    async def _fetch_data_status(self, client: ApiClient) -> CoreDataStatus:
        return await client._request_json("GET", "/v1/local/data/status", CoreDataStatus.from_json)

    async def _adopt_data_status(self, client: ApiClient, status: CoreDataStatus) -> CoreDataStatus:
        previous = self._data_status
        self._data_status = status
        if not status.terms_ready:
            client.set_dictionary_ready(False)
            client.invalidate_dictionary_revision()
            return status
        client.set_dictionary_ready(True)
        previous_ready = bool(previous and previous.terms_ready)
        if previous is None or previous.revision != status.revision or not previous_ready:
            client.invalidate_dictionary_revision()
            try:
                await client.get_dictionary()
            except ClientError as exc:
                if exc.code == ERROR_CANCELLED:
                    raise
        return status

    async def refresh_status(self) -> CoreDataStatus:
        client = self._require_client()
        return await self._adopt_data_status(client, await self._fetch_data_status(client))

    async def refresh_capabilities(self) -> frozenset[str]:
        return await self._require_client().get_capabilities()

    async def update_llm_config(self, **fields: Any) -> dict[str, Any]:
        mapping = {name: value for name, value in fields.items() if value is not None}
        if not mapping:
            return {}
        client = self._require_client()
        body = await client._request_json("POST", "/v1/local/llm-config", json=mapping)
        if not isinstance(body, Mapping) or not isinstance(body.get("configured"), bool):
            raise ClientError(ERROR_UNKNOWN)
        self._remember_llm_config(mapping)
        await self.refresh_capabilities()
        return dict(body)

    def _remember_llm_config(self, mapping: Mapping[str, Any]) -> None:
        for name, value in mapping.items():
            if name == "provider_preset":
                self._llm_config.pop("provider_preset", None)
                self._provider_preset = str(value).strip() or None
            else:
                self._llm_config[name] = value

    def _cleanup_protection(self, requested: Sequence[str] | None) -> list[str] | None:
        if requested is None:
            return None
        return sorted({*(str(name) for name in requested), *self.protected_revisions()})

    async def request_dictionary_update(
        self,
        *,
        force: bool = False,
        base_url_prefix: str | None = None,
        protected_revisions: Sequence[str] | None = None,
    ) -> bool:
        client = self._require_client()
        body: dict[str, Any] = {"force": bool(force)}
        if base_url_prefix is not None:
            body["base_url_prefix"] = base_url_prefix
        if (protected := self._cleanup_protection(protected_revisions)) is not None:
            body["protected_revisions"] = protected
        try:
            await client._request("POST", "/v1/local/data/update", json=body)
        except ClientError as exc:
            if exc.status_code == 409:
                return False
            raise
        return True

    async def cancel_dictionary_update(self) -> bool:
        body = await self._require_client()._request_json("POST", "/v1/local/data/cancel")
        return isinstance(body, Mapping) and body.get("cancelled") is True

    async def import_dictionary(
        self, source: str | Path, *, protected_revisions: Sequence[str] | None = None
    ) -> CoreDataStatus:
        path = Path(source)
        if not path.is_absolute() or not path.is_file():
            raise CoreManagerError("the dictionary to import is not an absolute file path")
        client = self._require_client()
        body: dict[str, Any] = {"path": str(path)}
        if (protected := self._cleanup_protection(protected_revisions)) is not None:
            body["protected_revisions"] = protected
        payload = await client._request_json("POST", "/v1/local/data/import", json=body)
        if not isinstance(payload, Mapping):
            raise ClientError(ERROR_UNKNOWN)
        status = await self.refresh_status()
        await self.refresh_capabilities()
        return status

    async def wait_until_data_settles(
        self,
        *,
        timeout: float = DEFAULT_DATA_SETTLE_TIMEOUT,
        poll: float = DATA_POLL_SECONDS,
        on_status: Callable[[CoreDataStatus], None] | None = None,
    ) -> CoreDataStatus:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        interval = max(float(poll), MIN_DATA_POLL_SECONDS)
        while True:
            try:
                status = await self.refresh_status()
            except ClientError as exc:
                if exc.code == ERROR_CANCELLED or exc.code != ERROR_RATE_LIMITED:
                    raise
                if (remaining := deadline - loop.time()) <= 0:
                    raise CoreManagerError("timed out waiting for the dictionary update") from None
                await asyncio.sleep(min(RATE_LIMIT_BACKOFF_SECONDS, remaining))
                continue
            if on_status is not None:
                on_status(status)
            if not status.updating:
                if status.state == "error":
                    raise CoreManagerError(status.error or "the dictionary update failed")
                await self.refresh_capabilities()
                return status
            if (remaining := deadline - loop.time()) <= 0:
                raise CoreManagerError("timed out waiting for the dictionary update")
            await asyncio.sleep(min(interval, remaining))

    # -- Stop --------------------------------------------------------------

    async def stop(self) -> None:
        self._stopping = True
        client, self._client = self._client, None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._shutdown_timeout
        drained = False
        if client is not None:
            if self.running and (remaining := deadline - loop.time()) > 0:
                try:
                    await asyncio.wait_for(client._request("POST", "/v1/local/shutdown"), remaining)
                    drained = True
                except (ClientError, OSError, asyncio.TimeoutError):
                    drained = False
            close = asyncio.create_task(client.aclose())
            _, pending = await asyncio.wait([close], timeout=max(0.05, deadline - loop.time()))
            if pending:
                close.cancel()
                _LOG.warning("Managed Core client did not close before timeout")
            elif not close.cancelled() and close.exception():
                _LOG.warning("Managed Core client close failed")
        await self._terminate(drained=drained, deadline=deadline)

    async def _terminate(self, *, drained: bool = False, deadline: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + self._shutdown_timeout
        process = self._process
        if process is not None:
            if process.stdin is not None:
                with contextlib.suppress(Exception):
                    process.stdin.close()
            if process.returncode is None and drained:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.wait(), max(0.0, deadline - loop.time()))
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), max(0.0, deadline - loop.time()))
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    try:
                        await asyncio.wait_for(process.wait(), 0.5)
                    except TimeoutError:
                        _LOG.warning("Managed Core did not finish reaping after kill")
            self._exit_code = process.returncode
        tasks = [t for t in (self._stdout_task, self._stderr_task, self._exit_task) if t is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=0.5)
            if pending:
                _LOG.warning("Managed Core has %d unfinished shutdown tasks", len(pending))
            for task in done:
                if not task.cancelled():
                    task.exception()
        self._stdout_task = self._stderr_task = self._exit_task = None
        if not self.running:
            self._process = None
        self._handshake = None
        self._data_status = None
        self._session_token = None
