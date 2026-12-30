"""Choose, verify and record the Core runtime this desktop runs.

The Core executable ships beside ``WuwaTerm.exe``, but it can also be updated
independently of the GUI: one verified release bundle per version directory
under the per-machine app data, and one small record describing the choice.
This module owns that choice and its trust chain; starting the process stays
in :mod:`~wuwaterm_client.core_manager`.

The record separates a CONFIRMED runtime from a PENDING one. Installing a
version only writes ``pending``; the next start trials it once, and only a
trial that passes is promoted to ``confirmed``. A failed trial is dropped,
recorded with its reason, and the session continues on the confirmed runtime
(or the built-in). Every record change is a short read-modify-write under a
file lock, and each step re-checks the record it changes, so one instance's
stale failure cannot erase another instance's newer choice. A downloaded
runtime that cannot start later on gives way to the built-in for that session
only; the record keeps it, so the next start tries it again.

What a choice has to survive, in order:

* the release is an official stable Core tag (``vX.Y.Z``; never ``web-v*``, a
  draft or a prerelease) and has the Windows ZIP, manifest and checksums;
* its ``release-manifest.json`` speaks this client's ``v1`` API and
  ``local-v1`` control surface;
* its data contract can read what the built-in writes and the built-in can
  read what it writes, for the dictionary schema AND the knowledge builder;
* the download is bounded by the fetcher, not by the size the manifest
  claims;
* the bundle is verified by :mod:`~wuwaterm_client.core_bundle` and staged in
  its own version directory on the same volume;
* the record is replaced atomically, and only after all of the above.

The process keeps the first choice of its session: a reconnect or a mode
switch reuses it, and installing, restoring or rolling back only changes what
the NEXT start does.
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
_WINDOWS_KERNEL = re.compile(r"wuwaterm_text_kernel-([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9})-cp[0-9]+-abi3-win_amd64\.whl")
_PROTOCOL = re.compile(r"v([0-9]+)\Z")
DICTIONARY_UPDATE_SUPPLEMENT = "supplement"

FetchBytes = Callable[[str], bytes]


class CoreUpdateError(RuntimeError):
    """A Core version cannot be listed, verified, installed or selected."""


class CoreCheckError(CoreUpdateError):
    """Only a fixed category and bounded numeric codes may reach settings."""

    def __init__(
        self, category: str, *, status: int | None = None, verify_code: int | None = None
    ):
        super().__init__(category)
        self.category = category
        self.status = status if type(status) is int and 100 <= status <= 599 else None
        self.verify_code = (
            verify_code if type(verify_code) is int and 0 < verify_code <= 2**31 - 1 else None
        )


# -- Network ---------------------------------------------------------------


def _network_error(exc: BaseException) -> CoreCheckError:
    # HTTPError is itself a URLError. Its reason is untrusted server text.
    if isinstance(exc, HTTPError):
        return CoreCheckError("http", status=exc.code)
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        return CoreCheckError("certificate", verify_code=getattr(reason, "verify_code", None))
    if isinstance(reason, ssl.SSLError):
        return CoreCheckError("tls")
    if isinstance(reason, TimeoutError):
        return CoreCheckError("timeout")
    if isinstance(reason, (socket.gaierror, socket.herror)):
        return CoreCheckError("dns")
    if isinstance(reason, IncompleteRead):
        return CoreCheckError("truncated")
    if isinstance(reason, ConnectionError):
        return CoreCheckError("connection")
    return CoreCheckError("unknown")


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise CoreUpdateError("Core download redirect is not HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _accept_header(url: str) -> str:
    # The GitHub API rejects application/octet-stream for its JSON listing
    # (HTTP 415); release assets are binary.
    if urlsplit(url).hostname == "api.github.com":
        return "application/vnd.github+json"
    return "application/octet-stream"


def fetch_bytes(url: str, *, limit: int = MAX_BUNDLE_BYTES, timeout: float = 30.0) -> bytes:
    """Fetch one public HTTPS asset, reading at most ``limit`` bytes.

    The limit is enforced while reading, not from the manifest's declared
    size: a server that streams more than it promised is cut off and refused.
    """
    if urlsplit(url).scheme != "https":
        raise CoreUpdateError("Core downloads must use HTTPS")
    request = Request(
        url,
        headers={
            "Accept": _accept_header(url),
            "User-Agent": "wuwaterm-client-core-updates/1",
        },
    )
    try:
        # Keep system trust (including local enterprise roots) and augment it
        # only for the Core updater. Redirects use the same verified context.
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=certifi.where())
        opener = build_opener(_SafeRedirect(), HTTPSHandler(context=context))
        with opener.open(request, timeout=timeout) as response:
            # A bounded read can return a short body without raising IncompleteRead.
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
    """What a Core runtime says about itself in its ``core-manifest.json``."""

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
    """The recorded choice, split into what runs and what is only planned."""

    confirmed: str | None = None
    previous: str | None = None
    pending: str | None = None
    failed: tuple[CoreFailure, ...] = ()


@dataclass(frozen=True)
class CoreUpdateState:
    """One read-only snapshot for the settings page."""

    builtin_version: str | None
    selection: CoreSelection
    upcoming: RuntimeChoice
    installed_versions: tuple[str, ...]


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def editor_kernel_version() -> str | None:
    """Read the native distribution loaded by this GUI, independent of the Core process."""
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
    names = set()
    for asset in assets:
        if isinstance(asset, Mapping) and isinstance(asset.get("name"), str):
            names.add(asset["name"])
    return names


def stable_versions(payload: bytes | str) -> tuple[CoreVersion, ...]:
    """Stable, complete Core releases in ``payload``, newest first.

    A GitHub release listing mixes Core and Web tags and includes drafts and
    prereleases. Only ``vX.Y.Z`` with both flags false is a Core release this
    client may offer, and only when the Windows ZIP, the release manifest and
    SHA256SUMS are actually attached - a tag alone is not a downloadable Core.
    """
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
        if not isinstance(tag, str):
            continue
        match = _STABLE_TAG.fullmatch(tag)
        if match is None:
            continue
        version = ".".join(match.groups())
        required = {
            f"wuwaterm-core-{version}-windows-x64.zip",
            "release-manifest.json",
            "SHA256SUMS",
        }
        assets = _release_asset_names(item)
        if not required <= assets:
            continue
        # A published Windows wheel can flag an editor update. It is never
        # installed into this process and is not an API compatibility gate.
        kernels = {m[1] for name in assets if (m := _WINDOWS_KERNEL.fullmatch(name))}
        found.setdefault(version, CoreVersion(version, tag, kernels.pop() if len(kernels) == 1 else None))
    return tuple(found[version] for version in sorted(found, key=version_key, reverse=True))


# -- Identity and compatibility -------------------------------------------


def install_dir() -> Path:
    """The directory holding the GUI executable and its bundled ``core/``."""
    return Path(sys.executable).resolve().parent


def local_app_dir() -> Path:
    """Per-machine storage for Core binaries and their choice.

    ``%LOCALAPPDATA%`` is the non-roaming profile: a 20 MiB runtime per version
    does not belong in a roaming profile, and neither does a record that points
    into it. Settings stay in :func:`~wuwaterm_client.config.app_data_dir`.
    """
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / APP_DIR_NAME
    return app_data_dir()


def builtin_runtime_dir(install_root: Path | None = None) -> Path:
    return (Path(install_root) if install_root is not None else install_dir()) / CORE_DIR_NAME


def read_identity(runtime_dir: Path) -> CoreIdentity | None:
    """Read a runtime's own manifest, or None when it is missing or invalid."""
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
    return CoreIdentity(
        version=version,
        api_protocol=dict(api_protocol),
        data_contract=dict(data_contract),
    )


def _protocol_key(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, str):
        return None
    match = _PROTOCOL.fullmatch(value)
    return (int(match.group(1)),) if match is not None else None


def speaks_client(api_protocol: Mapping[str, object]) -> bool:
    """Whether a Core's API and local-control versions fit this client."""
    version = api_protocol.get("version")
    if version not in SUPPORTED_API_VERSIONS:
        return False
    if api_protocol.get("local_control_version") != LOCAL_CONTROL_VERSION:
        return False
    key = _protocol_key(version)
    lowest = _protocol_key(api_protocol.get("min_client_protocol"))
    highest = _protocol_key(api_protocol.get("max_client_protocol"))
    if key is None or lowest is None or highest is None:
        return False
    return lowest <= key <= highest


def _schema_range(contract: Mapping[str, object]) -> tuple[int, int] | None:
    terms = contract.get("terms_schema_version")
    readable = contract.get("min_readable_terms_schema")
    if isinstance(terms, bool) or isinstance(readable, bool):
        return None
    if not isinstance(terms, int) or not isinstance(readable, int):
        return None
    if not 0 < readable <= terms:
        return None
    return readable, terms


def data_contracts_compatible(first: Mapping[str, object], second: Mapping[str, object]) -> bool:
    """Whether each Core can read what the other writes.

    ``terms_schema_version`` is what a build writes and
    ``min_readable_terms_schema`` the oldest it can read. Overlapping ranges
    are not enough: a reader of 2-3 that writes 3 and a reader of 3-4 that
    writes 4 overlap at 3, yet the first cannot read the second's output and a
    rollback would be locked out. So the written schemas must be the same, and
    the knowledge builder version must match too - a different builder writes a
    knowledge database the other runtime rejects.
    """
    left = _schema_range(first)
    right = _schema_range(second)
    if left is None or right is None:
        return False
    if left[1] != right[1]:
        return False
    left_kb = first.get("kb_builder_version")
    right_kb = second.get("kb_builder_version")
    return isinstance(left_kb, str) and bool(left_kb) and left_kb == right_kb


def usable_with_builtin(identity: CoreIdentity, builtin: CoreIdentity) -> bool:
    return speaks_client(identity.api_protocol) and data_contracts_compatible(
        identity.data_contract, builtin.data_contract
    )


# -- Installed versions ----------------------------------------------------


def versions_dir(app_dir: Path | None = None) -> Path:
    return (Path(app_dir) if app_dir is not None else local_app_dir()) / VERSIONS_DIR_NAME


def selection_path(app_dir: Path | None = None) -> Path:
    return (Path(app_dir) if app_dir is not None else local_app_dir()) / SELECTION_FILE_NAME


def runtime_executable(version: str, app_dir: Path | None = None) -> Path:
    return versions_dir(app_dir) / version / WINDOWS_ENTRYPOINT


def installed_identity(version: str, app_dir: Path | None = None) -> CoreIdentity | None:
    return read_identity(versions_dir(app_dir) / version)


def installed_versions(app_dir: Path | None = None) -> tuple[str, ...]:
    """Version directories this profile has, newest first."""
    root = versions_dir(app_dir)
    try:
        entries = [entry for entry in root.iterdir() if entry.is_dir() and not entry.is_symlink()]
    except OSError:
        return ()
    versions = {
        entry.name
        for entry in entries
        if _VERSION.fullmatch(entry.name) is not None
        and (entry / WINDOWS_ENTRYPOINT).is_file()
    }
    return tuple(sorted(versions, key=version_key, reverse=True))


# -- The selection record --------------------------------------------------


def _stored_version(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and _VERSION.fullmatch(value) is not None:
        return value
    return None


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
        version = _stored_version(item.get("version"))
        reason = item.get("reason")
        if version is None or version in seen or not isinstance(reason, str):
            continue
        seen.add(version)
        failures.append(CoreFailure(version, reason[:MAX_REASON_CHARS]))
    return tuple(failures)


def read_selection(path: Path | None = None) -> CoreSelection:
    """The recorded choice; anything unreadable means the built-in runtime."""
    target = Path(path) if path is not None else selection_path()
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return CoreSelection()
    if not isinstance(document, Mapping):
        return CoreSelection()
    if document.get("schema") != SELECTION_SCHEMA:
        return CoreSelection()
    confirmed = _stored_version(document.get("confirmed"))
    previous = _stored_version(document.get("previous"))
    pending = _stored_version(document.get("pending"))
    if previous == confirmed:
        previous = None
    if pending == confirmed:
        pending = None
    return CoreSelection(
        confirmed=confirmed,
        previous=previous,
        pending=pending,
        failed=_stored_failures(document.get("failed")),
    )


def write_selection(record: CoreSelection, path: Path | None = None) -> None:
    """Replace the record atomically, in the same directory.

    A crash, a power loss or a full disk can leave the old file or the new
    one, never a truncated one: the bytes are flushed to a temporary file and
    published with one ``os.replace``.
    """
    target = Path(path) if path is not None else selection_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "schema": SELECTION_SCHEMA,
            "confirmed": record.confirmed,
            "previous": record.previous,
            "pending": record.pending,
            "failed": [
                {"version": failure.version, "reason": failure.reason}
                for failure in record.failed
            ],
        },
        indent=2,
        sort_keys=True,
    )
    atomic_write_bytes(target, payload.encode("utf-8"))


@contextlib.contextmanager
def _record_lock(target: Path) -> Iterator[None]:
    """One short exclusive lock around a read-modify-write of the record."""
    path = target.with_name(SELECTION_LOCK_NAME)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _update_selection(
    mutate: Callable[[CoreSelection], CoreSelection],
    path: Path | None = None,
) -> CoreSelection:
    """Read, change and write the record while no other instance can interleave.

    ``mutate`` re-checks the fields it depends on in the record it is given:
    a stale instance therefore returns the record unchanged instead of
    overwriting a newer choice.
    """
    target = Path(path) if path is not None else selection_path()
    with _record_lock(target):
        current = read_selection(target)
        updated = mutate(current)
        if updated != current:
            write_selection(updated, target)
        return updated


# -- The session's fixed choice -------------------------------------------


@dataclass(frozen=True)
class RuntimeChoice:
    """The runtime this process decided to use, resolved once."""

    executable: Path | None
    version: str | None
    # "external": WUWATERM_CORE_EXECUTABLE; "source": an unfrozen checkout;
    # "builtin": the runtime shipped with the GUI; "selected": a downloaded one.
    origin: str
    # Set only when THIS start recovered automatically: the version or versions that failed.
    fallback_from: str | None = None
    # False when the trial outcome could not be written to the record.
    recorded: bool = True

    def bundled_web_version(self) -> str | None:
        """Static workbench shipped in this bundle, independent of any Web override."""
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
        # Only the running Core decides which data a normal update fetches.
        if self.origin == "source":
            from wuwaterm.constants import get_source_profile

            try:
                profile = get_source_profile()
            except ValueError:
                return None
            if not profile.expected_game_version:
                return None
            return profile.expected_game_version, profile.pinned_commit
        if self.executable is None:
            return None
        identity = read_identity(self.executable.parent)
        if identity is None:
            return None
        version = identity.data_contract.get("game_version")
        commit = identity.data_contract.get("data_commit")
        if isinstance(version, str) and isinstance(commit, str) and commit:
            return version, commit
        return None

    def has_published_update(self, data_dir: Path, previous: DictionarySnapshot) -> bool:
        """Only join a complete publication for this running Core's own data."""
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
    """Make this process ignore the recorded choice (``--self-check``).

    The packaged self-check must prove the runtime shipped with the GUI, even
    on a machine that selected another version for normal use.
    """
    global _isolated, _runtime_choice, _trial_version
    _isolated = True
    _runtime_choice = None
    _trial_version = None


def _reset_session_choice() -> None:
    global _runtime_choice, _trial_version
    _runtime_choice = None
    _trial_version = None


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
    override = os.environ.get(CORE_EXECUTABLE_ENV, "").strip()
    if override:
        return RuntimeChoice(Path(override), None, "external", fallback_from)
    if not getattr(sys, "frozen", False):
        return RuntimeChoice(None, None, "source", fallback_from)
    if builtin is None:
        builtin = read_identity(builtin_runtime_dir(install_root))
    builtin_version = builtin.version if builtin is not None else None
    if _isolated or builtin is None:
        return RuntimeChoice(
            _bundled_executable(install_root), builtin_version, "builtin", fallback_from
        )
    failed = {item.version for item in record.failed}
    for version in (record.pending, record.confirmed):
        if version is None or version in failed:
            continue
        if version == builtin_version:
            bundled = _bundled_executable(install_root)
            if bundled is None:
                continue
            return RuntimeChoice(bundled, version, "builtin", fallback_from)
        if _runtime_usable(version, builtin, app_dir):
            return RuntimeChoice(
                runtime_executable(version, app_dir), version, "selected", fallback_from
            )
    return RuntimeChoice(
        _bundled_executable(install_root), builtin_version, "builtin", fallback_from
    )


def session_runtime() -> RuntimeChoice:
    """The first choice of this process, reused by every later caller.

    A reconnect or a mode switch asks again; the answer cannot change under
    them, so a running session never swaps Core behind the user's back.
    """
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
    """The pending version this session still has to trial, or None.

    Only the first start of a session trials; a success or failure clears
    this, so reconnects and mode switches never repeat it.
    """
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
        # The runtime itself is verified and keeps serving this session; only
        # the record is stale, and the next start simply trials it again.
        if _runtime_choice is not None:
            _runtime_choice = dataclasses.replace(_runtime_choice, recorded=False)
        return False
    return True


def trial_failed(reason: str) -> RuntimeChoice | None:
    """Drop the failed pending trial, record why, and restore a usable runtime.

    The record update only touches the pending version this session actually
    tried: another instance's newer pending choice is left alone. The restored
    choice is the confirmed runtime when it is still usable, otherwise the
    built-in one, and its ``fallback_from`` names the failed version. A record
    that cannot be written does not stop the restore - the session must never
    reconnect to the version that just failed - and ``recorded`` says so.
    """
    global _trial_version, _runtime_choice
    version = _trial_version
    if version is None:
        return session_runtime()
    if _runtime_choice is not None and _runtime_choice.origin == "builtin":
        # With no distinct fallback, a reconnect must still verify the bundle.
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
        _resolve_runtime(
            record=dataclasses.replace(record, pending=None), fallback_from=version
        ),
        recorded=recorded,
    )
    if _runtime_choice.version == version:
        # The confirmed installation disappeared during the record update.
        _trial_version = version
        return None
    return _runtime_choice


def fell_back_to_builtin(version: str) -> None:
    """The built-in is serving because downloaded ``version`` could not start.

    The record stays as it is: a runtime that already passed its trial can fail
    for a passing reason, so the next start tries it again.
    """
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
    """What the existing dictionary on disk already provides."""

    terms: bool
    knowledge: bool


def readiness_floor(data_dir: Path) -> ReadinessFloor:
    """The active revision's published readiness, read without changing it.

    A selected Core must not lose what the previous runtime could serve. An
    empty or unreadable pointer is an empty floor: a first run may bootstrap.
    """
    snapshot = read_active_snapshot(Path(data_dir))
    return ReadinessFloor(
        terms=snapshot.terms_db is not None,
        knowledge=snapshot.knowledge_db is not None,
    )


def trial_problem(
    *,
    expected_version: str | None,
    reported_version: str | None,
    status_terms_ready: bool | None,
    status_knowledge_ready: bool | None,
    floor: ReadinessFloor,
) -> str | None:
    """Why a freshly started Core must not be kept, or None when it is usable.

    ``None`` readiness fields mean the child never stated a data status. An
    empty floor allows a first-run bootstrap, but an existing terms or
    knowledge database must stay ready: a version that cannot read it is a
    downgrade, not an update.
    """
    if expected_version is not None and reported_version != expected_version:
        return "the started Core is not the selected version"
    if status_terms_ready is None or status_knowledge_ready is None:
        return "the started Core reported no data status"
    if floor.terms and not status_terms_ready:
        return "the started Core cannot serve the existing dictionary"
    if floor.knowledge and not status_knowledge_ready:
        return "the started Core cannot serve the existing knowledge base"
    return None


# -- The settings-facing service -----------------------------------------


class CoreUpdateService:
    """List, install and select Core versions for this profile.

    Disk-only operations are synchronous; the two that touch the network are
    coroutines so a Qt caller can run them as tasks. Nothing here starts a
    process or changes the running session's pinned runtime.
    """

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
        """Display the next start and rollback controls from the same selection."""
        builtin = self._builtin_identity()
        selection = self.selection()
        return CoreUpdateState(
            builtin_version=builtin.version if builtin else None,
            selection=selection,
            upcoming=_resolve_runtime(app_dir=self._app_dir, install_root=self._install_root,
                                      record=selection, builtin=builtin),
            installed_versions=installed_versions(self._app_dir) if list_installed else (),
        )

    async def available(self) -> tuple[CoreVersion, ...]:
        """Ask GitHub for stable Core releases; the caller starts this."""
        try:
            payload = await asyncio.to_thread(self._fetch, RELEASES_URL)
        except CoreCheckError:
            raise
        except Exception as exc:
            # The default downloader wraps transport errors. Other fetchers
            # can raise them directly. Never expose arbitrary transport text.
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
        """Verify, stage and schedule ``version``; the running session keeps its choice.

        Only ``pending`` changes: the confirmed runtime stays until the next
        start trials the new one successfully. The record changes only after
        the bundle is fully verified, so a failed download or a rejected
        manifest leaves the previous choice intact.
        """
        if _VERSION.fullmatch(version) is None:
            raise CoreUpdateError("the Core version is not X.Y.Z")
        release = await asyncio.to_thread(self._inspect, version)
        builtin = self._builtin_identity()
        if builtin is None:
            raise CoreUpdateError("the built-in Core cannot be identified")
        # Checked before the ZIP is downloaded: a bundle this GUI cannot read
        # (or roll back from) is never fetched.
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
            pending = None if version == record.confirmed else version
            return dataclasses.replace(record, pending=pending, failed=failed)

        return _update_selection(schedule, self._selection_path())

    def restore_builtin(self) -> CoreSelection:
        """Select the runtime shipped with the GUI; downloaded versions stay."""

        def restore(record: CoreSelection) -> CoreSelection:
            if record.confirmed is None and record.pending is None:
                return record
            return dataclasses.replace(
                record,
                confirmed=None,
                previous=(
                    record.confirmed if record.confirmed is not None else record.previous
                ),
                pending=None,
            )

        return _update_selection(restore, self._selection_path())

    def rollback(self) -> CoreSelection:
        """Schedule the previous version for a cold-start trial.

        The target is checked with the same rules a start uses - executable,
        manifest identity, client protocol and data compatibility - and only a
        usable one becomes ``pending``. A failed check never changes the
        record.
        """
        target = self.selection().previous
        if target is None:
            return self.restore_builtin()
        builtin = self._builtin_identity()
        if builtin is None:
            raise CoreUpdateError("the built-in Core cannot be identified")
        if target == builtin.version:
            return self.restore_builtin()

        def schedule(record: CoreSelection) -> CoreSelection:
            if record.previous != target:
                return record
            if any(item.version == target for item in record.failed):
                return record
            if not _runtime_usable(target, builtin, self._app_dir):
                return record
            return dataclasses.replace(record, pending=target)

        updated = _update_selection(schedule, self._selection_path())
        if updated.pending != target:
            # Never claim a rollback that did not happen: a failed target
            # leaves the record exactly as it was.
            raise CoreUpdateError("the previous Core version is not usable any more")
        return updated
