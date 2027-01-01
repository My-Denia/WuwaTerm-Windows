"""The managed Core: one child process this application owns, driven over ``/v1``.

Since Core ships as a standalone runtime, a desktop install no longer has to
run the engine inside the GUI process: it can launch ``wuwaterm-core serve
--local-managed`` on a loopback port, hand it one session token on stdin, and
talk to it through the same :class:`~wuwaterm_client.api.ApiClient` the remote
mode already uses. This module owns that process and nothing else:

* where Core comes from (:func:`managed_core_command`), and where its
  dictionary revisions live (:func:`managed_core_data_dir`);
* the launch arguments, the stdin bootstrap, and the one-line handshake Core
  prints once it is listening;
* the version and capability negotiation that decides whether this client and
  that Core can work together at all;
* the ``/v1/local/*`` control surface (dictionary status, LLM configuration,
  data update/import, shutdown) as methods on this manager, which owns the
  process they describe;
* stopping it gracefully first, with bounded waits and diagnostics if the
  operating system has yet to reap a killed child.

Three rules shape the design:

* **Nothing here is exotic to the rest of the app.** The workbench keeps
  holding an ``ApiClient``; this manager drives the same client over the same
  authenticated transport and only adds the ``/v1/local/*`` control calls a
  ``--local-managed`` process serves. Views do not learn a second client type.
* **The user's data outlives the process.** A failed start or an import that
  Core refuses only stops the child; no revision, manuscript or setting is
  deleted or rewritten here. The data directory is created if missing and
  otherwise left alone, and every operation that changes a revision goes
  through Core's own atomic publish.
* **Failure is a fallback, not a half state.** ``start()`` either returns a
  working client or raises after the child is gone, so a caller can keep using
  whatever client it had before. A Core that is merely *unready* (a first run
  with no dictionary yet) is not a failure: it is a real state that allows the
  guided download, and it never counts as ready.

Remote mode never touches this module: a server the user points at is reached
by address, and no process is started for it.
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

# The control surface's own version, independent of ``/v1``: a client
# negotiates both, and a change to ``/v1/local/*`` must not look like a change
# to the public contract.
LOCAL_CONTROL_VERSION = "local-v1"
# Core's managed session token shape (``wtd1.local.<64 hex>``). It is a wire
# constant of the managed mode, not a secret format of this client.
LOCAL_BEARER_PREFIX = "wtd1.local."
SESSION_TOKEN_HEX_CHARS = 64
CORE_DATA_DIR_NAME = "data"
CORE_DIR_NAME = "core"
CORE_EXECUTABLE_NAME = "wuwaterm-core.exe" if os.name == "nt" else "wuwaterm-core"
# An explicit override, for a deploy layout or a test that names the runtime.
CORE_EXECUTABLE_ENV = "WUWATERM_CORE_EXECUTABLE"

# Bounds, all of them enforced rather than assumed: a child that never prints
# its handshake, a handshake line that is not JSON, or a stderr that a broken
# Core fills forever must each end in a bounded, reported failure.
DEFAULT_STARTUP_TIMEOUT = 60.0
DEFAULT_SHUTDOWN_TIMEOUT = 15.0
HANDSHAKE_MAX_CHARS = 64 * 1024
STDERR_KEEP_CHARS = 16 * 1024
_MAX_VERSION_CHARS = 64
_MAX_REVISION_CHARS = 128
_MAX_STATE_CHARS = 64
_MAX_ERROR_CHARS = 300
_MAX_REQUEST_ID_CHARS = 256
# Core bounds /v1/local/* at 120 requests a minute per device (the same
# window as cancel and shutdown), so a status poll must stay well under it:
# one second is 60 a minute. A caller cannot lower it below the floor, and a
# 429 backs off instead of failing a long download or build.
DATA_POLL_SECONDS = 1.0
MIN_DATA_POLL_SECONDS = 1.0
RATE_LIMIT_BACKOFF_SECONDS = 2.0
DEFAULT_DATA_SETTLE_TIMEOUT = 900.0

# The Windows job handle must live exactly as long as this process: closing it
# kills every process in the job. Module level is the only scope with that
# lifetime.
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


# --------------------------------------------------------------------------
# Where Core and its data come from
# --------------------------------------------------------------------------


def bundled_core_executable() -> Path | None:
    """The Core runtime shipped next to this application, if any.

    The install layout is ``<InstallDir>/WuwaTerm/`` for the app plus a
    read-only ``core/`` beside its executable.
    """
    candidate = (
        Path(sys.executable).resolve().parent / CORE_DIR_NAME / CORE_EXECUTABLE_NAME
    )
    return candidate if candidate.is_file() else None


def _has_managed_entry_point() -> bool:
    try:
        return importlib.util.find_spec("wuwaterm.core_cli") is not None
    except (ImportError, ValueError):
        return False


def managed_core_command() -> tuple[str, ...] | None:
    """The argv prefix that runs Core, or ``None`` when this build has none.

    An explicit :data:`CORE_EXECUTABLE_ENV` wins, then the bundled runtime, and
    only in an unfrozen (source or wheel) install does the current interpreter
    run the ``wuwaterm.core_cli`` entry point. A frozen GUI executable cannot
    run Python modules with -m, so a frozen build without a bundled runtime honestly
    reports none rather than launching a second copy of the GUI.
    """
    override = os.environ.get(CORE_EXECUTABLE_ENV, "").strip()
    if override:
        return (override,)
    bundled = bundled_core_executable()
    if bundled is not None:
        return (str(bundled),)
    if getattr(sys, "frozen", False):
        return None
    if not _has_managed_entry_point():
        return None
    return (sys.executable, "-m", "wuwaterm.core_cli")


def managed_core_data_dir() -> Path:
    """Where the managed Core keeps its revisions (``%APPDATA%/WuwaTerm/data``).

    Both source and packaged builds use ``active.json`` + ``revisions/<name>/``.
    """
    return app_data_dir() / CORE_DATA_DIR_NAME


# --------------------------------------------------------------------------
# The documents Core states
# --------------------------------------------------------------------------


def _bounded_text(value: object, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ValueError(f"{name} is not a bounded non-empty string")
    return value


def _optional_text(value: object, name: str, limit: int) -> str | None:
    if value is None:
        return None
    return _bounded_text(value, name, limit)


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} is not a boolean")
    return value


def _schema_version(value: object, name: str) -> int | None:
    """A schema version as Core states it: an integer, or its decimal string.

    ``wuwaterm.db.SCHEMA_VERSION`` is a string, so the managed status document
    carries ``"3"`` where the field reads as a number. Both forms mean the same
    version and neither is guessed at.
    """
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
    """The one line Core prints on stdout once it is listening."""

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
        # The session token goes to this address on every request: anything
        # but this machine's loopback would put it on a network.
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
            core_version=_bounded_text(
                payload.get("core_version"), "core_version", _MAX_VERSION_CHARS
            ),
            api_version=_bounded_text(
                payload.get("api_version"), "api_version", _MAX_VERSION_CHARS
            ),
            local_control_version=_bounded_text(
                payload.get("local_control_version"),
                "local_control_version",
                _MAX_VERSION_CHARS,
            ),
            terms_ready=_strict_bool(payload.get("terms_ready"), "terms_ready"),
            knowledge_ready=_strict_bool(
                payload.get("knowledge_ready"), "knowledge_ready"
            ),
        )


@dataclass(frozen=True)
class CoreDataStatus:
    """A validated ``GET /v1/local/data/status`` document.

    ``state`` is Core's own word for the latest attempt (``unready``,
    ``ready``, ``ready_terms_only``, ``downloading``, ``building_terms``,
    ``building_knowledge``, ``cancelled``, ``error``); it is kept as a bounded
    string so a newer Core can add one without this client misreading it.
    ``terms_ready`` and ``knowledge_ready`` describe the ACTIVE revision, not
    the attempt: a failed update keeps the previous dictionary usable.
    """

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
        """Whether the active dictionary can answer requests now."""
        return self.terms_ready

    @property
    def bootstrap_required(self) -> bool:
        """A first run with no dictionary: a guided download, never "ready"."""
        return not self.terms_ready

    @classmethod
    def from_json(cls, payload: object) -> CoreDataStatus:
        if not isinstance(payload, Mapping):
            raise ValueError("the data status is not an object")
        progress = payload.get("progress")
        if progress is not None and not isinstance(progress, Mapping):
            raise ValueError("the data status progress is not an object")
        raw_current = payload.get("data_current")
        data_current = None if raw_current is None else _strict_bool(raw_current, "data_current")
        return cls(
            state=_bounded_text(payload.get("state"), "state", _MAX_STATE_CHARS),
            revision=_optional_text(
                payload.get("revision"), "revision", _MAX_REVISION_CHARS
            ),
            terms_ready=_strict_bool(payload.get("terms_ready"), "terms_ready"),
            knowledge_ready=_strict_bool(
                payload.get("knowledge_ready"), "knowledge_ready"
            ),
            updating=_strict_bool(payload.get("updating"), "updating"),
            error=_optional_text(payload.get("error"), "error", _MAX_ERROR_CHARS),
            progress=dict(progress) if isinstance(progress, Mapping) else None,
            source_game_version=_optional_text(
                payload.get("source_game_version"),
                "source_game_version",
                _MAX_VERSION_CHARS,
            ),
            pinned_commit=_optional_text(
                payload.get("pinned_commit"), "pinned_commit", 64
            ),
            terms_schema_version=_schema_version(
                payload.get("terms_schema_version"), "terms_schema_version"
            ),
            min_readable_terms_schema=_schema_version(
                payload.get("min_readable_terms_schema"), "min_readable_terms_schema"
            ),
            request_id=_optional_text(
                payload.get("request_id"), "request_id", _MAX_REQUEST_ID_CHARS
            ),
            data_current=data_current,
        )


def _valid_revision_name(value: object) -> bool:
    """A plain revision directory name - the shape Core names revisions with.

    Core validates authoritatively (``safe_revision_name``); this only keeps a
    value that could never be one from being sent on every update.
    """
    if not isinstance(value, str) or not value or len(value) > _MAX_REVISION_CHARS:
        return False
    if value in (".", "..") or value != value.strip():
        return False
    return all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in value)


# --------------------------------------------------------------------------
# The process half
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ManagedCoreState:
    """One immutable view of the manager for a UI or a test."""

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
    """Put ``pid`` in a job killed when this process ends (Windows only).

    Best effort by design. Core also watches ``--parent-pid`` and exits on its
    own within half a second, so a failure here costs a slower exit for a hung
    child, never an orphan. On any other platform there is nothing to bind:
    the parent-death stdin pipe and the parent-pid watch are the guarantee.
    """
    if os.name != "nt":
        return False
    global _WIN32_JOB
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # ctypes defaults to a 32-bit signed int for both the arguments and
        # the return value. A 64-bit HANDLE is truncated or sign-extended that
        # way, and the failure would be swallowed by the fallback below -
        # the job would simply never bind. Every function used here states
        # its real prototype.
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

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
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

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
            # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            limits.BasicLimitInformation.LimitFlags = 0x2000
            if not kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                kernel32.CloseHandle(job)
                return False
            _WIN32_JOB = job
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        process = kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process:
            return False
        try:
            return bool(kernel32.AssignProcessToJobObject(job, process))
        finally:
            kernel32.CloseHandle(process)
    except Exception:  # noqa: BLE001 - the parent-pid watch is the fallback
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
        self._data_dir = (
            Path(data_dir) if data_dir is not None else managed_core_data_dir()
        )
        self._command = tuple(command) if command is not None else None
        # Held for the bootstrap line only. Never logged, never in argv.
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
        # The active revision as Core's data status states it (a directory
        # name), kept here and not in the client: ApiClient's dictionary
        # revision is the /v1/dictionary content digest, a different thing.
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
        """What the attached server lists now; empty once it is not running."""
        client = self._client
        if client is None or not self.running:
            return frozenset()
        return client.capabilities

    @property
    def data_status(self) -> CoreDataStatus | None:
        """Core's last stated dictionary status, while the process is alive."""
        return self._data_status if self.running else None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def exit_code(self) -> int | None:
        """The child's exit status once it ended, else ``None``."""
        process = self._process
        if process is not None and process.returncode is not None:
            return process.returncode
        return self._exit_code

    @property
    def stderr_tail(self) -> str:
        """The last bounded stderr text, for a failure report - never logged."""
        return "".join(self._stderr_tail)[-STDERR_KEEP_CHARS:]

    @property
    def unavailable_reason(self) -> str | None:
        """Why no managed Core can run here, or ``None`` when one can."""
        if self._command is not None:
            return None
        if managed_core_command() is None:
            return "this build has no managed Core runtime"
        return None

    def state(self) -> ManagedCoreState:
        running = self.running
        # A process that ended on its own must not keep reporting the last
        # status it served: ready is a statement about a live dictionary.
        status = self._data_status if running else None
        handshake = self._handshake if running else None
        return ManagedCoreState(
            running=running,
            unavailable_reason=self.unavailable_reason,
            core_version=handshake.core_version if handshake else None,
            api_version=handshake.api_version if handshake else None,
            local_control_version=(
                handshake.local_control_version if handshake else None
            ),
            terms_ready=bool(status and status.terms_ready),
            knowledge_ready=bool(status and status.knowledge_ready),
            revision=status.revision if status else None,
            state=status.state if status else None,
            updating=bool(status and status.updating),
            capabilities=self.capabilities,
        )

    # -- Revision protection ----------------------------------------------

    def protect_revision(self, revision: str | None) -> None:
        """Keep one revision readable across data cleanup.

        Core's cleanup always keeps the active revision and the newest
        readable one; this set is for the revisions a rollback target (a
        previous or built-in Core) still needs, which only the caller knows.
        """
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
        """Launch Core, negotiate, and return the client bound to it.

        ``command`` names the runtime for this start only (a downloaded Core
        version); it wins over the manager's own command and the build's
        default resolution. ``llm_config={}`` deliberately starts without any
        remembered model configuration.

        Raises :class:`CoreUnavailableError` when this build has no runtime,
        or :class:`CoreStartError` when the child could not be brought up.
        In both cases the child is already gone and the data directory is
        exactly as it was; the caller keeps the client it had.
        """
        if self.running:
            raise CoreManagerError("the managed Core is already running")
        if self._client is not None or self._process is not None:
            # A child that died on its own leaves its client behind; close it
            # before another one is started rather than leaking the connection.
            await self.stop()
        if command is not None:
            resolved = tuple(command)
        elif self._command is not None:
            resolved = self._command
        else:
            resolved = managed_core_command()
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
        # A restart is a new process: nothing of the previous one survives.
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
            raise CoreStartError(
                f"managed Core did not become usable ({type(exc).__name__})"
            ) from exc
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
        # A separately frozen executable must use its own Python runtime.
        env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        creationflags = 0
        if os.name == "nt":
            # Like CPython multiprocessing (bpo-35797), start the interpreter
            # directly. A venv redirector would own the PID we authenticate,
            # while its child would report a different PID in the handshake.
            if (
                not getattr(sys, "frozen", False)
                and argv[0] == sys.executable
                and sys.executable != sys._base_executable
            ):
                argv[0] = sys._base_executable
                env["__PYVENV_LAUNCHER__"] = sys.executable
            # The GUI has no console and the child must not open one.
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Any relative write a crashing child makes stays in the app's own
            # data directory, not in the install directory or the launch cwd.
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
        stdin = process.stdin
        if stdin is None:  # pragma: no cover - created with a pipe above
            raise CoreStartError("the managed Core has no stdin")
        line = (json.dumps(bootstrap, sort_keys=True) + "\n").encode("utf-8")
        try:
            stdin.write(line)
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise CoreStartError(
                "the managed Core exited before its bootstrap"
            ) from None

    async def _read_handshake(
        self, process: asyncio.subprocess.Process
    ) -> CoreHandshake:
        stdout = process.stdout
        if stdout is None:  # pragma: no cover - created with a pipe above
            raise CoreStartError("the managed Core has no stdout")
        try:
            raw = await asyncio.wait_for(stdout.readline(), self._startup_timeout)
        except asyncio.TimeoutError:
            raise CoreStartError(
                "the managed Core did not report a listening port"
            ) from None
        except ValueError:
            raise CoreStartError("the managed Core handshake line is too long") from None
        if not raw:
            raise CoreStartError("the managed Core exited before its handshake")
        # The handshake is the only line this client reads from stdout.
        # Anything a Core or a library writes after it would fill the pipe
        # buffer and wedge the child, so the rest is drained and discarded.
        self._stdout_task = asyncio.create_task(self._drain_stdout(process))
        try:
            return CoreHandshake.from_line(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise CoreStartError("the managed Core handshake is not usable") from None

    async def _negotiate(self) -> ApiClient:
        process = self._process
        if process is None:  # pragma: no cover - only after a failed spawn
            raise CoreStartError("the managed Core is not running")
        handshake = await self._read_handshake(process)
        if handshake.pid != process.pid:
            # A handshake from another process would point the token at it.
            raise CoreIncompatibleError(
                "the managed Core handshake names another process"
            )
        if core_version_too_old(handshake.core_version):
            raise CoreTooOldError("the managed Core needs an upgrade")
        if handshake.api_version not in SUPPORTED_API_VERSIONS:
            raise CoreIncompatibleError("the managed Core speaks another API version")
        if handshake.local_control_version != LOCAL_CONTROL_VERSION:
            raise CoreIncompatibleError(
                "the managed Core speaks another local control version"
            )
        self._handshake = handshake
        client = ApiClient(
            f"http://{handshake.host}:{handshake.port}",
            token_provider=self._bearer,
            timeout=self._request_timeout,
            translate_timeout=self._translate_timeout,
        )
        try:
            async def checked(label: str, call):
                """One startup probe, named in the failure and never echoing its body."""
                try:
                    return await call
                except ClientError as exc:
                    if exc.code == ERROR_UNSUPPORTED_CORE:
                        raise CoreTooOldError("the managed Core needs an upgrade") from None
                    raise CoreStartError(
                        f"the managed Core refused the {label} probe ({exc.code})"
                    ) from None

            if not await checked("health", self._local_health(client)):
                raise CoreStartError("the managed Core is not serving")
            status = await checked("data status", self._fetch_data_status(client))
            # A first run with no dictionary is a documented state, not a
            # failure. Core answers 503 for dictionary-backed reads (#549)
            # and still answers /v1/capabilities with the ones that need no
            # dictionary (structure-check-v1), so readiness and provenance
            # are skipped then but capabilities are never assumed empty.
            if status.terms_ready:
                if not await checked("readiness", self._local_readiness(client)):
                    # An active dictionary the process cannot serve is not a
                    # usable Core; falling back is safer than starting on it.
                    raise CoreStartError(
                        "the managed Core cannot serve its active dictionary"
                    )
                meta = await checked("meta", client.get_meta())
                if meta.api_version not in SUPPORTED_API_VERSIONS:
                    raise CoreIncompatibleError(
                        "the managed Core reports another API version"
                    )
            await checked("capabilities", client.get_capabilities())
            await self._adopt_data_status(client, status)
        except BaseException:
            with contextlib.suppress(Exception):
                await client.aclose()
            raise
        return client

    def _bearer(self, origin: str | None = None) -> str | None:
        """The managed session credential; ``origin`` is the loopback address."""
        token = self._session_token
        return f"{LOCAL_BEARER_PREFIX}{token}" if token else None

    # -- Supervision -------------------------------------------------------

    async def _drain_stderr(self, process: asyncio.subprocess.Process) -> None:
        stderr = process.stderr
        if stderr is None:  # pragma: no cover - created with a pipe above
            return
        kept = 0
        while True:
            chunk = await stderr.read(4096)
            if not chunk:
                return
            text = chunk.decode("utf-8", "replace")
            self._stderr_tail.append(text)
            kept += len(text)
            while kept > STDERR_KEEP_CHARS and len(self._stderr_tail) > 1:
                kept -= len(self._stderr_tail.pop(0))

    async def _drain_stdout(self, process: asyncio.subprocess.Process) -> None:
        """Consume everything after the handshake line so the pipe never fills."""
        stdout = process.stdout
        if stdout is None:  # pragma: no cover - created with a pipe above
            return
        while True:
            chunk = await stdout.read(4096)
            if not chunk:
                return

    async def _watch_exit(self, process: asyncio.subprocess.Process) -> None:
        code = await process.wait()
        self._exit_code = code
        if self._stopping:
            return
        # A Core that died on its own must not look live: the handshake and
        # the status it last served are dropped and the dictionary state
        # becomes unready, so collision checks block instead of passing.
        # Whoever owns this manager decides when to start it again.
        self._handshake = None
        self._data_status = None
        client = self._client
        if client is not None:
            client.set_dictionary_ready(False)
            if self._on_exit is not None:
                self._on_exit()

    # -- Operations --------------------------------------------------------
    #
    # The /v1/local/* control surface belongs to this manager, not to the
    # public ApiClient: it goes through the same authenticated transport
    # (``_request``) so there is one bearer, one origin guard and one timeout
    # policy, but no second client type and no duplicated state.

    def _require_client(self) -> ApiClient:
        client = self._client
        if client is None or not self.running:
            raise CoreManagerError("the managed Core is not running")
        return client

    async def _local_health(self, client: ApiClient) -> bool:
        """``GET /healthz`` - the process is serving. No credential needed."""
        response = await client._request("GET", "/healthz")
        body = client._json(response)
        return isinstance(body, Mapping) and body.get("status") == "ok"

    async def _local_readiness(self, client: ApiClient) -> bool:
        """``GET /readyz`` - the process can answer requests now.

        A 503 is the documented answer for an unready process (a first run
        with no dictionary, or an unreadable dependency) and is reported as
        ``False``; every other failure is raised.
        """
        try:
            response = await client._request("GET", "/readyz")
        except ClientError as exc:
            if exc.status_code == 503:
                return False
            raise
        body = client._json(response)
        return isinstance(body, Mapping) and body.get("status") == "ready"

    async def _fetch_data_status(self, client: ApiClient) -> CoreDataStatus:
        response = await client._request("GET", "/v1/local/data/status")
        return client._parsed(CoreDataStatus.from_json, client._json(response))

    async def _adopt_data_status(
        self, client: ApiClient, status: CoreDataStatus
    ) -> CoreDataStatus:
        """Remember Core's status and publish dictionary readiness.

        Readiness and generation are separate facts. ``status.revision`` is
        the active revision's DIRECTORY name, while the client's dictionary
        revision is the ``/v1/dictionary`` content digest. Only readiness is
        published here; the digest is invalidated when the directory
        generation changes (or the dictionary stops being readable) and read
        once for the new generation - never overwritten with a directory
        name, and never asked for twice in one generation.
        """
        previous = self._data_status
        self._data_status = status
        if not status.terms_ready:
            client.set_dictionary_ready(False)
            client.invalidate_dictionary_revision()
            return status
        client.set_dictionary_ready(True)
        previous_ready = bool(previous and previous.terms_ready)
        generation_changed = previous is None or previous.revision != status.revision
        if generation_changed or not previous_ready:
            client.invalidate_dictionary_revision()
            try:
                await client.get_dictionary()
            except ClientError as exc:
                if exc.code == ERROR_CANCELLED:
                    raise
                # Identity is provenance, not the status. Keeping the old
                # digest would mix two dictionaries and retrying every poll
                # would spend the control window on the same failing answer.
        return status

    async def refresh_status(self) -> CoreDataStatus:
        """Re-read the dictionary status and publish it to the client."""
        client = self._require_client()
        return await self._adopt_data_status(
            client, await self._fetch_data_status(client)
        )

    async def refresh_capabilities(self) -> frozenset[str]:
        """Re-read the server's capability list, ready or not.

        Capabilities can be data-gated; after a revision switch the old list
        is no longer the answer. An unready server still answers with the
        capabilities that need no dictionary (structure-check-v1), so an
        empty dictionary is never assumed to mean an empty list.
        """
        return await self._require_client().get_capabilities()

    async def update_llm_config(self, **fields: Any) -> dict[str, Any]:
        """Change the model configuration of the running Core.

        Only the fields given are sent; ``api_key`` is merged into the
        process's memory and is never written to disk or echoed back. The
        accepted values are also remembered for a restart of the child, an
        empty string included: clearing a key or a preset must not come back
        as its old value the next time Core is launched.
        """
        mapping = {name: value for name, value in fields.items() if value is not None}
        if not mapping:
            return {}
        client = self._require_client()
        response = await client._request("POST", "/v1/local/llm-config", json=mapping)
        body = client._json(response)
        if not isinstance(body, Mapping) or not isinstance(
            body.get("configured"), bool
        ):
            raise ClientError(ERROR_UNKNOWN)
        self._remember_llm_config(mapping)
        await self.refresh_capabilities()
        return dict(body)

    def _remember_llm_config(self, mapping: Mapping[str, Any]) -> None:
        for name, value in mapping.items():
            if name == "provider_preset":
                # Core stores an empty preset as none.
                self._llm_config.pop("provider_preset", None)
                self._provider_preset = str(value).strip() or None
            else:
                self._llm_config[name] = value

    def _cleanup_protection(
        self, requested: Sequence[str] | None
    ) -> list[str] | None:
        """The explicit cleanup list, or ``None`` to keep Core's fail-safe.

        Core deletes nothing when the field is omitted: the caller has not
        said what must stay readable. Only an explicit request (even an empty
        list) opts into cleanup, and then the active revision and every
        revision registered with :meth:`protect_revision` are merged in.
        """
        if requested is None:
            return None
        names = {str(name) for name in requested}
        names.update(self.protected_revisions())
        return sorted(names)

    async def request_dictionary_update(
        self,
        *,
        force: bool = False,
        base_url_prefix: str | None = None,
        protected_revisions: Sequence[str] | None = None,
    ) -> bool:
        """Start a background dictionary rebuild; ``False`` if one is running.

        This is also the first-run path: an unready Core accepts the update and
        stays unready until the build publishes a revision.
        """
        client = self._require_client()
        body: dict[str, Any] = {"force": bool(force)}
        if base_url_prefix is not None:
            body["base_url_prefix"] = base_url_prefix
        protected = self._cleanup_protection(protected_revisions)
        if protected is not None:
            body["protected_revisions"] = protected
        try:
            await client._request("POST", "/v1/local/data/update", json=body)
        except ClientError as exc:
            if exc.status_code == 409:
                return False
            raise
        return True

    async def cancel_dictionary_update(self) -> bool:
        """Ask Core to cancel the running update; ``False`` if none was."""
        client = self._require_client()
        response = await client._request("POST", "/v1/local/data/cancel")
        body = client._json(response)
        return isinstance(body, Mapping) and body.get("cancelled") is True

    async def import_dictionary(
        self,
        source: str | Path,
        *,
        protected_revisions: Sequence[str] | None = None,
    ) -> CoreDataStatus:
        """Import one external terms database and re-read the status.

        Core validates and copies the file, then publishes the revision
        atomically; a refusal leaves the active revision untouched, which is
        why the status is re-read rather than assumed.
        """
        path = Path(source)
        if not path.is_absolute() or not path.is_file():
            raise CoreManagerError(
                "the dictionary to import is not an absolute file path"
            )
        client = self._require_client()
        body: dict[str, Any] = {"path": str(path)}
        protected = self._cleanup_protection(protected_revisions)
        if protected is not None:
            body["protected_revisions"] = protected
        response = await client._request("POST", "/v1/local/data/import", json=body)
        payload = client._json(response)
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
        """Poll until no update is running, bounded by ``timeout``.

        Returns the settled status; raises when the update failed or the wait
        ran out. A failed update keeps the previous revision active - the
        status says so and this method reports it, rather than pretending the
        dictionary is gone. The poll is floored so a caller cannot spend the
        control window faster than Core allows, and a 429 backs off (the
        sleep is the cancellation point) instead of ending a long build.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        interval = max(float(poll), MIN_DATA_POLL_SECONDS)
        while True:
            try:
                status = await self.refresh_status()
            except ClientError as exc:
                if exc.code == ERROR_CANCELLED or exc.code != ERROR_RATE_LIMITED:
                    raise
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise CoreManagerError(
                        "timed out waiting for the dictionary update"
                    ) from None
                await asyncio.sleep(min(RATE_LIMIT_BACKOFF_SECONDS, remaining))
                continue
            if on_status is not None:
                on_status(status)
            if not status.updating:
                if status.state == "error":
                    raise CoreManagerError(
                        status.error or "the dictionary update failed"
                    )
                await self.refresh_capabilities()
                return status
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise CoreManagerError("timed out waiting for the dictionary update")
            await asyncio.sleep(min(interval, remaining))

    # -- Stop --------------------------------------------------------------

    async def stop(self) -> None:
        """Ask Core to shut down, then make sure the process is gone.

        One deadline covers the graceful request, drain and termination.
        A final bounded wait lets the OS reap a killed child and close pipes. A
        process that already exited is not asked to shut down over loopback
        (on Windows that is a two-second refused-connection retry), and no
        file in the data directory is touched either way.
        """
        self._stopping = True
        client, self._client = self._client, None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._shutdown_timeout
        drained = False
        if client is not None:
            if self.running:
                remaining = deadline - loop.time()
                if remaining > 0:
                    try:
                        await asyncio.wait_for(
                            client._request("POST", "/v1/local/shutdown"),
                            remaining,
                        )
                        drained = True
                    except (ClientError, OSError, asyncio.TimeoutError):
                        # The child is stopped below regardless; a failed
                        # request only costs the graceful window.
                        drained = False
            close = asyncio.create_task(client.aclose())
            _, pending = await asyncio.wait([close], timeout=max(0.05, deadline - loop.time()))
            if pending:
                close.cancel()
                _LOG.warning("Managed Core client did not close before timeout")
            elif not close.cancelled() and close.exception():
                _LOG.warning("Managed Core client close failed")
        await self._terminate(drained=drained, deadline=deadline)

    async def _terminate(
        self, *, drained: bool = False, deadline: float | None = None
    ) -> None:
        """Stop the child: a graceful drain first when one was requested.

        ``drained`` means the caller already asked Core to shut down over
        ``/v1/local/shutdown``; the process then gets the rest of the deadline
        to finish on its own, and only a process still alive after that is
        terminated and then killed.
        """
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + self._shutdown_timeout
        process = self._process
        if process is not None:
            stdin = process.stdin
            if stdin is not None:
                with contextlib.suppress(Exception):
                    stdin.close()
            if process.returncode is None and drained:
                remaining = max(0.0, deadline - loop.time())
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.wait(), remaining)
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                remaining = max(0.0, deadline - loop.time())
                try:
                    await asyncio.wait_for(process.wait(), remaining)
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
        self._stdout_task = None
        self._stderr_task = None
        self._exit_task = None
        if not self.running:
            self._process = None
        self._handshake = None
        # The status belonged to that process; a restart starts from none.
        self._data_status = None
        # The credential lives exactly as long as the managed session.
        self._session_token = None
