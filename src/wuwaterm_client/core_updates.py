"""Choose, verify and record the Core runtime this desktop runs.

Separates a CONFIRMED runtime from a PENDING trial, persists selection records
atomically under an exclusive file lock, and pins one runtime choice per session.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import re
import socket
import ssl
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from http.client import IncompleteRead
from importlib import metadata
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import certifi

from .api import SUPPORTED_API_VERSIONS
from .config import APP_DIR_NAME, app_data_dir
from .core_bundle import (
    MAX_BUNDLE_BYTES,
    WINDOWS_ENTRYPOINT,
    WINDOWS_PLATFORM,
    CoreBundleError,
    CoreRelease,
    fetch_release,
    stage_release,
    verify_runtime,
)
from .core_manager import CORE_EXECUTABLE_ENV, LOCAL_CONTROL_VERSION
from .file_io import atomic_write_bytes
from .services.dictionary_bootstrap import DictionarySnapshot, read_active_snapshot

REPOSITORY = "My-Denia/WuwaTerm"
RELEASES_URL = f"https://api.github.com/repos/{REPOSITORY}/releases?per_page=100"
DOWNLOAD_ROOT = f"https://github.com/{REPOSITORY}/releases/download"
CORE_DIR_NAME = "core"
VERSIONS_DIR_NAME = "core-versions"
SELECTION_FILE_NAME = "core-selection.json"
SELECTION_LOCK_NAME = "core-selection.lock"
SELECTION_SCHEMA = 2
MAX_FAILURES = 4
MAX_REASON_CHARS = 300
INNER_MANIFEST_NAME = "core-manifest.json"
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
_STABLE_TAG = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)\Z")
_WINDOWS_KERNEL = re.compile(
    r"wuwaterm_text_kernel-([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9})-cp[0-9]+-abi3-win_amd64\.whl"
)
_PROTOCOL = re.compile(r"v([0-9]+)\Z")
DICTIONARY_UPDATE_SUPPLEMENT = "supplement"

FetchBytes = Callable[[str], bytes]

_NETWORK_ERROR_CATEGORIES: tuple[tuple[type[BaseException] | tuple[type[BaseException], ...], str], ...] = (
    (ssl.SSLError, "tls"),
    (TimeoutError, "timeout"),
    ((socket.gaierror, socket.herror), "dns"),
    (IncompleteRead, "truncated"),
    (ConnectionError, "connection"),
)


class CoreUpdateError(RuntimeError):
    """A Core version cannot be listed, verified, installed or selected."""


class CoreCheckError(CoreUpdateError):
    """Fixed error category and bounded numeric codes safe for settings UI."""

    def __init__(self, category: str, *, status: int | None = None, verify_code: int | None = None):
        super().__init__(category)
        self.category = category
        self.status = status if type(status) is int and 100 <= status <= 599 else None
        self.verify_code = (
            verify_code if type(verify_code) is int and 0 < verify_code <= 2**31 - 1 else None
        )


# -- Network ---------------------------------------------------------------


def _network_error(exc: BaseException) -> CoreCheckError:
    if isinstance(exc, HTTPError):
        return CoreCheckError("http", status=exc.code)
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        return CoreCheckError("certificate", verify_code=getattr(reason, "verify_code", None))
    for exc_type, category in _NETWORK_ERROR_CATEGORIES:
        if isinstance(reason, exc_type):
            return CoreCheckError(category)
    return CoreCheckError("unknown")


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise CoreUpdateError("Core download redirect is not HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _accept_header(url: str) -> str:
    return "application/vnd.github+json" if urlsplit(url).hostname == "api.github.com" else "application/octet-stream"


def fetch_bytes(url: str, *, limit: int = MAX_BUNDLE_BYTES, timeout: float = 30.0) -> bytes:
    """Fetch one public HTTPS asset, enforcing ``limit`` while streaming."""
    if urlsplit(url).scheme != "https":
        raise CoreUpdateError("Core downloads must use HTTPS")
    request = Request(
        url,
        headers={"Accept": _accept_header(url), "User-Agent": "wuwaterm-client-core-updates/1"},
    )
    try:
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=certifi.where())
        opener = build_opener(_SafeRedirect(), HTTPSHandler(context=context))
        with opener.open(request, timeout=timeout) as response:
            expected = getattr(response, "length", None) if url == RELEASES_URL else None
            payload = response.read(limit + 1)
            if isinstance(expected, int) and len(payload) <= limit and len(payload) < expected:
                raise CoreCheckError("truncated")
    except (OSError, ValueError) as exc:
        raise CoreUpdateError("Core download failed or was inaccessible") from exc
    if len(payload) > limit:
        raise CoreUpdateError("Core download exceeds its size limit")
    return payload


# -- Versions --------------------------------------------------------------


@dataclass(frozen=True)
class CoreVersion:
    """One stable Core release, newest first in a listing."""

    version: str
    tag: str
    editor_kernel: str | None = None

    def offers_newer_kernel(self, installed: str) -> bool:
        return bool(self.editor_kernel and version_key(self.editor_kernel) > version_key(installed))


@dataclass(frozen=True)
class CoreIdentity:
    """What a Core runtime declares in ``core-manifest.json``."""

    version: str
    api_protocol: Mapping[str, object]
    data_contract: Mapping[str, object]


@dataclass(frozen=True)
class CoreFailure:
    """One runtime that failed to start, and why."""

    version: str
    reason: str


@dataclass(frozen=True)
class CoreSelection:
    """Recorded choice split into active confirmed vs planned pending."""

    confirmed: str | None = None
    previous: str | None = None
    pending: str | None = None
    failed: tuple[CoreFailure, ...] = ()


@dataclass(frozen=True)
class CoreUpdateState:
    """Read-only snapshot for the settings page."""

    builtin_version: str | None
    selection: CoreSelection
    upcoming: RuntimeChoice
    installed_versions: tuple[str, ...]


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def editor_kernel_version() -> str | None:
    try:
        installed = metadata.version("wuwaterm-text-kernel")
    except metadata.PackageNotFoundError:
        return None
    return installed if len(installed) < 32 and _VERSION.fullmatch(installed) else None


def _release_base_url(version: str) -> str:
    if _VERSION.fullmatch(version) is None:
        raise CoreUpdateError("the Core version is not X.Y.Z")
    return f"{DOWNLOAD_ROOT}/v{version}"


def _release_asset_names(item: Mapping[str, object]) -> set[str]:
    assets = item.get("assets")
    if not isinstance(assets, list):
        return set()
    return {
        asset["name"]
        for asset in assets
        if isinstance(asset, Mapping) and isinstance(asset.get("name"), str)
    }


def stable_versions(payload: bytes | str) -> tuple[CoreVersion, ...]:
    """Stable, complete Core releases in ``payload``, newest first."""
    try:
        document = json.loads(payload)
    except (TypeError, ValueError, RecursionError) as exc:
        raise CoreCheckError("invalid_json") from exc
    if not isinstance(document, list):
        raise CoreCheckError("not_list")
    found: dict[str, CoreVersion] = {}
    for item in document:
        if not isinstance(item, Mapping):
            continue
        if item.get("draft") is not False or item.get("prerelease") is not False:
            continue
        tag = item.get("tag_name")
        if not isinstance(tag, str) or (match := _STABLE_TAG.fullmatch(tag)) is None:
            continue
        version = ".".join(match.groups())
        required = {f"wuwaterm-core-{version}-windows-x64.zip", "release-manifest.json", "SHA256SUMS"}
        assets = _release_asset_names(item)
        if not required <= assets:
            continue
        kernels = {m[1] for name in assets if (m := _WINDOWS_KERNEL.fullmatch(name))}
        found.setdefault(version, CoreVersion(version, tag, kernels.pop() if len(kernels) == 1 else None))
    return tuple(found[version] for version in sorted(found, key=version_key, reverse=True))


# -- Identity and compatibility -------------------------------------------


def install_dir() -> Path:
    return Path(sys.executable).resolve().parent


def local_app_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return Path(local) / APP_DIR_NAME if local else app_data_dir()


def builtin_runtime_dir(install_root: Path | None = None) -> Path:
    return (Path(install_root) if install_root is not None else install_dir()) / CORE_DIR_NAME


def read_identity(runtime_dir: Path) -> CoreIdentity | None:
    try:
        document = json.loads((Path(runtime_dir) / INNER_MANIFEST_NAME).read_bytes())
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(document, Mapping):
        return None
    version = document.get("version")
    api_protocol = document.get("api_protocol")
    data_contract = document.get("data_contract")
    if (
        not isinstance(version, str)
        or _VERSION.fullmatch(version) is None
        or document.get("platform") != WINDOWS_PLATFORM
        or document.get("entrypoint") != WINDOWS_ENTRYPOINT
        or not isinstance(api_protocol, Mapping)
        or not isinstance(data_contract, Mapping)
    ):
        return None
    return CoreIdentity(version=version, api_protocol=dict(api_protocol), data_contract=dict(data_contract))


def _protocol_key(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, str):
        return None
    match = _PROTOCOL.fullmatch(value)
    return (int(match.group(1)),) if match is not None else None


def speaks_client(api_protocol: Mapping[str, object]) -> bool:
    version = api_protocol.get("version")
    if version not in SUPPORTED_API_VERSIONS or api_protocol.get("local_control_version") != LOCAL_CONTROL_VERSION:
        return False
    key = _protocol_key(version)
    lowest = _protocol_key(api_protocol.get("min_client_protocol"))
    highest = _protocol_key(api_protocol.get("max_client_protocol"))
    return key is not None and lowest is not None and highest is not None and lowest <= key <= highest


def _schema_range(contract: Mapping[str, object]) -> tuple[int, int] | None:
    terms, readable = contract.get("terms_schema_version"), contract.get("min_readable_terms_schema")
    if isinstance(terms, bool) or isinstance(readable, bool):
        return None
    if not isinstance(terms, int) or not isinstance(readable, int) or not 0 < readable <= terms:
        return None
    return readable, terms


def data_contracts_compatible(first: Mapping[str, object], second: Mapping[str, object]) -> bool:
    """Require identical written terms schema and knowledge builder versions."""
    left, right = _schema_range(first), _schema_range(second)
    if left is None or right is None or left[1] != right[1]:
        return False
    left_kb = first.get("kb_builder_version")
    return isinstance(left_kb, str) and bool(left_kb) and left_kb == second.get("kb_builder_version")


def usable_with_builtin(identity: CoreIdentity, builtin: CoreIdentity) -> bool:
    return speaks_client(identity.api_protocol) and data_contracts_compatible(
        identity.data_contract, builtin.data_contract
    )


# -- Installed versions ----------------------------------------------------


def _resolved_app_dir(app_dir: Path | None) -> Path:
    return Path(app_dir) if app_dir is not None else local_app_dir()


def versions_dir(app_dir: Path | None = None) -> Path:
    return _resolved_app_dir(app_dir) / VERSIONS_DIR_NAME


def selection_path(app_dir: Path | None = None) -> Path:
    return _resolved_app_dir(app_dir) / SELECTION_FILE_NAME


def runtime_executable(version: str, app_dir: Path | None = None) -> Path:
    return versions_dir(app_dir) / version / WINDOWS_ENTRYPOINT


def installed_identity(version: str, app_dir: Path | None = None) -> CoreIdentity | None:
    return read_identity(versions_dir(app_dir) / version)


def installed_versions(app_dir: Path | None = None) -> tuple[str, ...]:
    root = versions_dir(app_dir)
    try:
        entries = [entry for entry in root.iterdir() if entry.is_dir() and not entry.is_symlink()]
    except OSError:
        return ()
    versions = {
        entry.name
        for entry in entries
        if _VERSION.fullmatch(entry.name) is not None and (entry / WINDOWS_ENTRYPOINT).is_file()
    }
    return tuple(sorted(versions, key=version_key, reverse=True))


# -- Selection record ------------------------------------------------------


def _stored_version(value: object) -> str | None:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) is not None else None


def _stored_failures(value: object) -> tuple[CoreFailure, ...]:
    if not isinstance(value, list):
        return ()
    failures: list[CoreFailure] = []
    seen: set[str] = set()
    for item in value:
        if len(failures) >= MAX_FAILURES:
            break
        if not isinstance(item, Mapping):
            continue
        version, reason = _stored_version(item.get("version")), item.get("reason")
        if version is None or version in seen or not isinstance(reason, str):
            continue
        seen.add(version)
        failures.append(CoreFailure(version, reason[:MAX_REASON_CHARS]))
    return tuple(failures)


def read_selection(path: Path | None = None) -> CoreSelection:
    target = Path(path) if path is not None else selection_path()
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return CoreSelection()
    if not isinstance(document, Mapping) or document.get("schema") != SELECTION_SCHEMA:
        return CoreSelection()
    confirmed = _stored_version(document.get("confirmed"))
    previous = _stored_version(document.get("previous"))
    pending = _stored_version(document.get("pending"))
    return CoreSelection(
        confirmed=confirmed,
        previous=None if previous == confirmed else previous,
        pending=None if pending == confirmed else pending,
        failed=_stored_failures(document.get("failed")),
    )


def write_selection(record: CoreSelection, path: Path | None = None) -> None:
    target = Path(path) if path is not None else selection_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "schema": SELECTION_SCHEMA,
            "confirmed": record.confirmed,
            "previous": record.previous,
            "pending": record.pending,
            "failed": [{"version": f.version, "reason": f.reason} for f in record.failed],
        },
        indent=2,
        sort_keys=True,
    )
    atomic_write_bytes(target, payload.encode("utf-8"))


def _lock_handle(handle, *, lock: bool) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if lock else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX if lock else fcntl.LOCK_UN)


@contextlib.contextmanager
def _record_lock(target: Path) -> Iterator[None]:
    path = target.with_name(SELECTION_LOCK_NAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        _lock_handle(handle, lock=True)
        try:
            yield
        finally:
            _lock_handle(handle, lock=False)


def _update_selection(
    mutate: Callable[[CoreSelection], CoreSelection], path: Path | None = None
) -> CoreSelection:
    target = Path(path) if path is not None else selection_path()
    with _record_lock(target):
        current = read_selection(target)
        updated = mutate(current)
        if updated != current:
            write_selection(updated, target)
        return updated


# -- Session choice --------------------------------------------------------


@dataclass(frozen=True)
class RuntimeChoice:
    """The runtime this process decided to use, resolved once."""

    executable: Path | None
    version: str | None
    origin: str
    fallback_from: str | None = None
    recorded: bool = True

    def bundled_web_version(self) -> str | None:
        if self.origin not in ("builtin", "selected") or not self.executable:
            return None
        from wuwaterm.workbench_archive import WorkbenchArchiveError, read_workbench_stamp

        try:
            stamp = read_workbench_stamp(
                self.executable.parent / "web",
                api_version=SUPPORTED_API_VERSIONS[0],
                local_control_version=LOCAL_CONTROL_VERSION,
            )
        except (WorkbenchArchiveError, RecursionError):
            return None
        return stamp.version if _VERSION.fullmatch(stamp.version) else None

    @cached_property
    def _dictionary_target(self) -> tuple[str, str] | None:
        if self.origin == "source":
            from wuwaterm.constants import get_source_profile

            try:
                profile = get_source_profile()
            except ValueError:
                return None
            return (profile.expected_game_version, profile.pinned_commit) if profile.expected_game_version else None
        if self.executable is None or (identity := read_identity(self.executable.parent)) is None:
            return None
        version = identity.data_contract.get("game_version")
        commit = identity.data_contract.get("data_commit")
        return (version, commit) if isinstance(version, str) and isinstance(commit, str) and commit else None

    def has_published_update(self, data_dir: Path, previous: DictionarySnapshot) -> bool:
        if not self._dictionary_target:
            return False
        published = read_active_snapshot(data_dir)
        return (
            published.knowledge_ready
            and published.revision != previous.revision
            and published.pinned_commit == self._dictionary_target[1]
        )

    def dictionary_update_for(self, snapshot: DictionarySnapshot) -> str | None:
        if not snapshot.terms_ready:
            return None
        supplement = DICTIONARY_UPDATE_SUPPLEMENT if snapshot.data_current is False else None
        if not self._dictionary_target:
            return supplement
        version, commit = self._dictionary_target
        if snapshot.pinned_commit == commit or not _VERSION.fullmatch(version):
            return supplement
        current = snapshot.source_game_version
        if current and _VERSION.fullmatch(current):
            if version_key(current) > version_key(version):
                return None
            if not snapshot.pinned_commit and current == version:
                return supplement
        elif not snapshot.pinned_commit:
            return supplement
        return version


_runtime_choice: RuntimeChoice | None = None
_trial_version: str | None = None
_isolated = False


def isolate() -> None:
    """Ignore the recorded choice (used by ``--self-check``)."""
    global _isolated, _runtime_choice, _trial_version
    _isolated = True
    _runtime_choice = _trial_version = None


def _reset_session_choice() -> None:
    global _runtime_choice, _trial_version
    _runtime_choice = _trial_version = None


def _bundled_executable(install_root: Path | None = None) -> Path | None:
    path = builtin_runtime_dir(install_root) / WINDOWS_ENTRYPOINT
    return path if path.is_file() else None


def _runtime_usable(version: str, builtin: CoreIdentity, app_dir: Path | None) -> bool:
    executable = runtime_executable(version, app_dir)
    identity = installed_identity(version, app_dir)
    return (
        executable.is_file()
        and identity is not None
        and identity.version == version
        and usable_with_builtin(identity, builtin)
    )


def _resolve_runtime(
    *,
    record: CoreSelection,
    builtin: CoreIdentity | None = None,
    app_dir: Path | None = None,
    install_root: Path | None = None,
    fallback_from: str | None = None,
) -> RuntimeChoice:
    if override := os.environ.get(CORE_EXECUTABLE_ENV, "").strip():
        return RuntimeChoice(Path(override), None, "external", fallback_from)
    if not getattr(sys, "frozen", False):
        return RuntimeChoice(None, None, "source", fallback_from)
    if builtin is None:
        builtin = read_identity(builtin_runtime_dir(install_root))
    builtin_version = builtin.version if builtin is not None else None
    if _isolated or builtin is None:
        return RuntimeChoice(_bundled_executable(install_root), builtin_version, "builtin", fallback_from)
    failed = {item.version for item in record.failed}
    for version in (record.pending, record.confirmed):
        if version is None or version in failed:
            continue
        if version == builtin_version:
            if (bundled := _bundled_executable(install_root)) is not None:
                return RuntimeChoice(bundled, version, "builtin", fallback_from)
            continue
        if _runtime_usable(version, builtin, app_dir):
            return RuntimeChoice(runtime_executable(version, app_dir), version, "selected", fallback_from)
    return RuntimeChoice(_bundled_executable(install_root), builtin_version, "builtin", fallback_from)


def session_runtime() -> RuntimeChoice:
    global _runtime_choice, _trial_version
    if _runtime_choice is None:
        record = read_selection()
        _runtime_choice = _resolve_runtime(record=record)
        if (
            not _isolated
            and record.pending == _runtime_choice.version
            and _runtime_choice.executable is not None
            and all(item.version != record.pending for item in record.failed)
        ):
            _trial_version = _runtime_choice.version
    return _runtime_choice


def session_trial_version() -> str | None:
    return _trial_version


def trial_succeeded() -> bool:
    """Promote the trialled pending version; False if the record was not saved."""
    global _trial_version, _runtime_choice
    version = _trial_version
    _trial_version = None
    if version is None:
        return True

    def promote(record: CoreSelection) -> CoreSelection:
        if record.pending != version:
            return record
        failed = tuple(item for item in record.failed if item.version != version)
        return dataclasses.replace(
            record, confirmed=version, previous=record.confirmed, pending=None, failed=failed
        )

    try:
        _update_selection(promote)
    except OSError:
        if _runtime_choice is not None:
            _runtime_choice = dataclasses.replace(_runtime_choice, recorded=False)
        return False
    return True


def trial_failed(reason: str) -> RuntimeChoice | None:
    """Drop the failed pending trial, record why, and restore a usable runtime."""
    global _trial_version, _runtime_choice
    version = _trial_version
    if version is None:
        return session_runtime()
    if _runtime_choice is not None and _runtime_choice.origin == "builtin":
        fallback = _resolve_runtime(record=dataclasses.replace(read_selection(), pending=None))
        if fallback.version == version:
            return None
    _trial_version = None

    def reject(record: CoreSelection) -> CoreSelection:
        if record.pending != version:
            return record
        failure = CoreFailure(version, reason[:MAX_REASON_CHARS])
        failed = (failure, *(item for item in record.failed if item.version != version))
        return dataclasses.replace(record, pending=None, failed=failed[:MAX_FAILURES])

    recorded = True
    try:
        record = _update_selection(reject)
    except OSError:
        recorded = False
        record = read_selection()
    _runtime_choice = dataclasses.replace(
        _resolve_runtime(record=dataclasses.replace(record, pending=None), fallback_from=version),
        recorded=recorded,
    )
    if _runtime_choice.version == version:
        _trial_version = version
        return None
    return _runtime_choice


def fell_back_to_builtin(version: str) -> None:
    global _runtime_choice
    previous = session_runtime()
    builtin = read_identity(builtin_runtime_dir())
    _runtime_choice = RuntimeChoice(
        _bundled_executable(),
        builtin.version if builtin is not None else None,
        "builtin",
        fallback_from=f"{previous.fallback_from}、{version}" if previous.fallback_from else version,
        recorded=previous.recorded,
    )


# -- Trial verification ----------------------------------------------------


@dataclass(frozen=True)
class ReadinessFloor:
    terms: bool
    knowledge: bool


def readiness_floor(data_dir: Path) -> ReadinessFloor:
    snapshot = read_active_snapshot(Path(data_dir))
    return ReadinessFloor(terms=snapshot.terms_db is not None, knowledge=snapshot.knowledge_db is not None)


def trial_problem(
    *,
    expected_version: str | None,
    reported_version: str | None,
    status_terms_ready: bool | None,
    status_knowledge_ready: bool | None,
    floor: ReadinessFloor,
) -> str | None:
    if expected_version is not None and reported_version != expected_version:
        return "the started Core is not the selected version"
    if status_terms_ready is None or status_knowledge_ready is None:
        return "the started Core reported no data status"
    if floor.terms and not status_terms_ready:
        return "the started Core cannot serve the existing dictionary"
    if floor.knowledge and not status_knowledge_ready:
        return "the started Core cannot serve the existing knowledge base"
    return None


# -- Settings-facing service -----------------------------------------------


class CoreUpdateService:
    """List, install and select Core versions for this profile."""

    def __init__(
        self,
        *,
        app_dir: Path | None = None,
        install_root: Path | None = None,
        fetch: FetchBytes = fetch_bytes,
    ) -> None:
        self._app_dir = Path(app_dir) if app_dir is not None else None
        self._install_root = Path(install_root) if install_root is not None else None
        self._fetch = fetch

    def _versions_dir(self) -> Path:
        return versions_dir(self._app_dir)

    def _selection_path(self) -> Path:
        return selection_path(self._app_dir)

    def _builtin_identity(self) -> CoreIdentity | None:
        return read_identity(builtin_runtime_dir(self._install_root))

    def selection(self) -> CoreSelection:
        return read_selection(self._selection_path())

    def state(self, *, list_installed: bool) -> CoreUpdateState:
        builtin = self._builtin_identity()
        selection = self.selection()
        return CoreUpdateState(
            builtin_version=builtin.version if builtin else None,
            selection=selection,
            upcoming=_resolve_runtime(
                app_dir=self._app_dir, install_root=self._install_root, record=selection, builtin=builtin
            ),
            installed_versions=installed_versions(self._app_dir) if list_installed else (),
        )

    async def available(self) -> tuple[CoreVersion, ...]:
        try:
            payload = await asyncio.to_thread(self._fetch, RELEASES_URL)
        except CoreCheckError:
            raise
        except Exception as exc:
            cause = exc.__cause__ if isinstance(exc, CoreUpdateError) else exc
            raise _network_error(cause or exc) from exc
        return stable_versions(payload)

    def _inspect(self, version: str) -> CoreRelease:
        try:
            release = fetch_release(_release_base_url(version), fetch=self._fetch)
        except CoreBundleError as exc:
            raise CoreUpdateError(str(exc)) from exc
        if release.tag != f"v{version}" or release.version != version:
            raise CoreUpdateError("the release manifest does not name the requested version")
        if not speaks_client(release.api_protocol):
            raise CoreUpdateError("the Core does not speak this client's API")
        return release

    async def install(self, version: str) -> CoreSelection:
        if _VERSION.fullmatch(version) is None:
            raise CoreUpdateError("the Core version is not X.Y.Z")
        release = await asyncio.to_thread(self._inspect, version)
        builtin = self._builtin_identity()
        if builtin is None:
            raise CoreUpdateError("the built-in Core cannot be identified")
        if not data_contracts_compatible(release.data_contract, builtin.data_contract):
            raise CoreUpdateError(
                "the Core's dictionary or knowledge schema is not compatible with this installation"
            )
        destination = self._versions_dir() / version
        try:
            if destination.exists():
                verify_runtime(destination, release)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(
                    stage_release,
                    release,
                    destination,
                    base_url=_release_base_url(version),
                    fetch=self._fetch,
                )
        except CoreBundleError as exc:
            raise CoreUpdateError(str(exc)) from exc

        def schedule(record: CoreSelection) -> CoreSelection:
            failed = tuple(item for item in record.failed if item.version != version)
            return dataclasses.replace(
                record, pending=None if version == record.confirmed else version, failed=failed
            )

        return _update_selection(schedule, self._selection_path())

    def restore_builtin(self) -> CoreSelection:
        def restore(record: CoreSelection) -> CoreSelection:
            if record.confirmed is None and record.pending is None:
                return record
            return dataclasses.replace(
                record,
                confirmed=None,
                previous=record.confirmed if record.confirmed is not None else record.previous,
                pending=None,
            )

        return _update_selection(restore, self._selection_path())

    def rollback(self) -> CoreSelection:
        target = self.selection().previous
        if target is None:
            return self.restore_builtin()
        builtin = self._builtin_identity()
        if builtin is None:
            raise CoreUpdateError("the built-in Core cannot be identified")
        if target == builtin.version:
            return self.restore_builtin()

        def schedule(record: CoreSelection) -> CoreSelection:
            if (
                record.previous != target
                or any(item.version == target for item in record.failed)
                or not _runtime_usable(target, builtin, self._app_dir)
            ):
                return record
            return dataclasses.replace(record, pending=target)

        updated = _update_selection(schedule, self._selection_path())
        if updated.pending != target:
            raise CoreUpdateError("the previous Core version is not usable any more")
        return updated
