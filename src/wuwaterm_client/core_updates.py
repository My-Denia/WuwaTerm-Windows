"""Choose, verify and record the Core runtime this desktop runs.

The Core executable ships beside ``WuwaTerm.exe``, but it can also be updated
independently of the GUI: one verified release bundle per version directory
under the per-user app data, and one small record naming the version this
profile wants. This module owns that choice and its trust chain; starting the
process stays in :mod:`~wuwaterm_client.core_manager`.

What a choice has to survive, in order:

* the release is an official stable Core tag (``vX.Y.Z``; never ``web-v*``, a
  draft or a prerelease);
* its ``release-manifest.json`` speaks this client's ``v1`` API and
  ``local-v1`` control surface;
* its data contract overlaps the built-in Core's in both directions, so
  neither runtime is locked out of the dictionary the other wrote;
* the download is bounded by the fetcher, not by the size the manifest
  claims;
* the bundle is verified by :mod:`~wuwaterm_client.core_bundle` and staged in
  its own version directory on the same volume;
* the record is replaced atomically, and only after all of the above.

The process keeps the first choice of its session: a reconnect or a mode
switch reuses it, and installing a version only changes what the NEXT start
runs. A selected version that fails its cold-start trial is retired first and
then replaced by the built-in, which is recorded so the next start does not
retry it.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .api import SUPPORTED_API_VERSIONS
from .config import app_data_dir
from .core_bundle import (
    MAX_BUNDLE_BYTES,
    WINDOWS_ENTRYPOINT,
    WINDOWS_PLATFORM,
    CoreBundleError,
    CoreRelease,
    fetch_release,
    stage_release,
)
from .core_manager import LOCAL_CONTROL_VERSION
from .services.dictionary_bootstrap import read_active_snapshot

REPOSITORY = "My-Denia/WuwaTerm"
RELEASES_URL = f"https://api.github.com/repos/{REPOSITORY}/releases?per_page=100"
DOWNLOAD_ROOT = f"https://github.com/{REPOSITORY}/releases/download"
CORE_DIR_NAME = "core"
VERSIONS_DIR_NAME = "core-versions"
SELECTION_FILE_NAME = "core-selection.json"
SELECTION_SCHEMA = 1
INNER_MANIFEST_NAME = "core-manifest.json"
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
_STABLE_TAG = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)\Z")
_PROTOCOL = re.compile(r"v([0-9]+)\Z")

FetchBytes = Callable[[str], bytes]


class CoreUpdateError(RuntimeError):
    """A Core version cannot be listed, verified, installed or selected."""


# -- Network ---------------------------------------------------------------


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise CoreUpdateError("Core download redirect is not HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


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
            "Accept": "application/octet-stream",
            "User-Agent": "wuwaterm-client-core-updates/1",
        },
    )
    try:
        with build_opener(_SafeRedirect()).open(request, timeout=timeout) as response:
            payload = response.read(limit + 1)
    except CoreUpdateError:
        raise
    except HTTPError as exc:
        raise CoreUpdateError(f"Core download failed (HTTP {exc.code})") from exc
    except (URLError, OSError, ValueError) as exc:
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


@dataclass(frozen=True)
class CoreIdentity:
    """What a Core runtime says about itself in its ``core-manifest.json``."""

    version: str
    api_protocol: Mapping[str, object]
    data_contract: Mapping[str, object]


@dataclass(frozen=True)
class CoreSelection:
    """The recorded choice: ``version=None`` means the bundled runtime."""

    version: str | None = None
    previous: str | None = None


@dataclass(frozen=True)
class CoreUpdateState:
    """One read-only snapshot for the settings page."""

    builtin_version: str | None
    selected_version: str | None
    previous_version: str | None
    installed_versions: tuple[str, ...]


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def release_base_url(version: str) -> str:
    if _VERSION.fullmatch(version) is None:
        raise CoreUpdateError("the Core version is not X.Y.Z")
    return f"{DOWNLOAD_ROOT}/v{version}"


def stable_versions(payload: bytes | str) -> tuple[CoreVersion, ...]:
    """Stable Core releases in ``payload``, newest first.

    A GitHub release listing mixes Core and Web tags and includes drafts and
    prereleases. Only ``vX.Y.Z`` with both flags false is a Core release this
    client may offer; ``web-v*`` never matches the tag shape.
    """
    try:
        document = json.loads(payload)
    except (TypeError, UnicodeError, ValueError) as exc:
        raise CoreUpdateError("the Core release listing is not JSON") from exc
    if not isinstance(document, list):
        raise CoreUpdateError("the Core release listing is not a list")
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
        found.setdefault(version, CoreVersion(version=version, tag=tag))
    return tuple(found[version] for version in sorted(found, key=_version_key, reverse=True))


# -- Identity and compatibility -------------------------------------------


def install_dir() -> Path:
    """The directory holding the GUI executable and its bundled ``core/``."""
    return Path(sys.executable).resolve().parent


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


def data_ranges_overlap(first: Mapping[str, object], second: Mapping[str, object]) -> bool:
    """Whether two Core data contracts can each read the other's range.

    ``terms_schema_version`` is what a build writes, ``min_readable_terms_schema``
    the oldest it can still read. Overlap is the strongest promise two builds can
    make without freezing every future schema upgrade: neither is locked out of
    the other's dictionary, and an existing revision inside either range stays
    readable.
    """
    left = _schema_range(first)
    right = _schema_range(second)
    if left is None or right is None:
        return False
    return right[0] <= left[1] and left[0] <= right[1]


def usable_with_builtin(identity: CoreIdentity, builtin: CoreIdentity) -> bool:
    return speaks_client(identity.api_protocol) and data_ranges_overlap(
        identity.data_contract, builtin.data_contract
    )


# -- Installed versions and the selection record --------------------------


def versions_dir(app_dir: Path | None = None) -> Path:
    return (Path(app_dir) if app_dir is not None else app_data_dir()) / VERSIONS_DIR_NAME


def selection_path(app_dir: Path | None = None) -> Path:
    return (Path(app_dir) if app_dir is not None else app_data_dir()) / SELECTION_FILE_NAME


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
    return tuple(sorted(versions, key=_version_key, reverse=True))


def _stored_version(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and _VERSION.fullmatch(value) is not None:
        return value
    return None


def read_selection(path: Path | None = None) -> CoreSelection:
    """The recorded choice; anything unreadable means the built-in runtime."""
    target = Path(path) if path is not None else selection_path()
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return CoreSelection()
    if not isinstance(document, Mapping) or document.get("schema") != SELECTION_SCHEMA:
        return CoreSelection()
    version = _stored_version(document.get("version"))
    previous = _stored_version(document.get("previous"))
    if previous == version:
        previous = None
    return CoreSelection(version=version, previous=previous)


def write_selection(record: CoreSelection, path: Path | None = None) -> None:
    """Replace the record atomically, in the same directory.

    A crash, a power loss or a full disk can leave the old file or the new
    one, never a truncated one: the bytes are flushed to a temporary file and
    published with one ``os.replace``.
    """
    target = Path(path) if path is not None else selection_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"schema": SELECTION_SCHEMA, "version": record.version, "previous": record.previous},
        indent=2,
        sort_keys=True,
    )
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{SELECTION_FILE_NAME}.", dir=target.parent
    )
    try:
        try:
            handle = os.fdopen(descriptor, "w", encoding="utf-8")
        except BaseException:
            os.close(descriptor)
            raise
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


# -- The session's fixed choice -------------------------------------------


@dataclass(frozen=True)
class RuntimeChoice:
    """The runtime this process decided to use, resolved once."""

    executable: Path | None
    version: str | None
    # "selected": a downloaded version; "builtin": the bundled one;
    # "source": an unfrozen checkout runs Core from the interpreter.
    origin: str


_runtime_choice: RuntimeChoice | None = None
_isolated = False


def isolate() -> None:
    """Make this process ignore the recorded choice (``--self-check``).

    The packaged self-check must prove the runtime shipped with the GUI, even
    on a machine that selected another version for normal use.
    """
    global _isolated, _runtime_choice
    _isolated = True
    _runtime_choice = None


def _reset_session_choice() -> None:
    global _runtime_choice
    _runtime_choice = None


def _resolve_runtime(
    app_dir: Path | None = None, install_root: Path | None = None
) -> RuntimeChoice:
    if not getattr(sys, "frozen", False):
        return RuntimeChoice(None, None, "source")
    builtin = read_identity(builtin_runtime_dir(install_root))
    builtin_version = builtin.version if builtin is not None else None
    if _isolated or builtin is None:
        return RuntimeChoice(None, builtin_version, "builtin")
    selection = read_selection(selection_path(app_dir))
    version = selection.version
    if version is not None and version != builtin_version:
        executable = runtime_executable(version, app_dir)
        identity = installed_identity(version, app_dir)
        if (
            executable.is_file()
            and identity is not None
            and usable_with_builtin(identity, builtin)
        ):
            return RuntimeChoice(executable, version, "selected")
    return RuntimeChoice(None, builtin_version, "builtin")


def session_runtime() -> RuntimeChoice:
    """The first choice of this process, reused by every later caller.

    A reconnect or a mode switch asks again; the answer cannot change under
    them, so a running session never swaps Core behind the user's back.
    """
    global _runtime_choice
    if _runtime_choice is None:
        _runtime_choice = _resolve_runtime()
    return _runtime_choice


def fallback_to_builtin(failed_version: str) -> None:
    """Pin this session to the built-in runtime and record why.

    Called after a selected version failed its trial and was stopped. The
    record keeps the failed version as ``previous`` so an explicit rollback
    can still retry it, while the next start goes to the known-good runtime.
    """
    global _runtime_choice
    builtin = read_identity(builtin_runtime_dir())
    _runtime_choice = RuntimeChoice(None, builtin.version if builtin else None, "builtin")
    write_selection(CoreSelection(version=None, previous=failed_version))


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

    def state(self) -> CoreUpdateState:
        builtin = self._builtin_identity()
        selection = self.selection()
        return CoreUpdateState(
            builtin_version=builtin.version if builtin is not None else None,
            selected_version=selection.version,
            previous_version=selection.previous,
            installed_versions=installed_versions(self._app_dir),
        )

    def restart_required(self) -> bool:
        """Whether the record now names a different runtime than this process.

        Selecting a version never switches a running session; the settings
        page shows this to say the choice applies on the next start. A record
        that cannot be used (incompatible with this GUI) is not reported as a
        pending change, because a restart would not change anything.
        """
        choice = _runtime_choice
        if choice is None:
            return False
        fresh = _resolve_runtime(self._app_dir, self._install_root)
        return (choice.origin, choice.version) != (fresh.origin, fresh.version)

    async def available(self) -> tuple[CoreVersion, ...]:
        """Ask GitHub for stable Core releases; the caller starts this."""
        payload = await asyncio.to_thread(self._fetch, RELEASES_URL)
        return stable_versions(payload)

    def _inspect(self, version: str) -> CoreRelease:
        try:
            release = fetch_release(release_base_url(version), fetch=self._fetch)
        except CoreBundleError as exc:
            raise CoreUpdateError(str(exc)) from exc
        if release.tag != f"v{version}" or release.version != version:
            raise CoreUpdateError("the release manifest does not name the requested version")
        if not speaks_client(release.api_protocol):
            raise CoreUpdateError("the Core does not speak this client's API")
        return release

    async def install(self, version: str) -> CoreUpdateState:
        """Verify, stage and select ``version``; the running session keeps its choice.

        The record changes only after the bundle is fully verified and its
        own manifest names the requested version, so a failed download or a
        rejected manifest leaves the previous choice intact and no record
        behind.
        """
        if _VERSION.fullmatch(version) is None:
            raise CoreUpdateError("the Core version is not X.Y.Z")
        release = await asyncio.to_thread(self._inspect, version)
        builtin = self._builtin_identity()
        if builtin is None:
            raise CoreUpdateError("the built-in Core cannot be identified")
        if not data_ranges_overlap(release.data_contract, builtin.data_contract):
            raise CoreUpdateError(
                "the Core's dictionary schema is not compatible with this installation"
            )
        executable = runtime_executable(version, self._app_dir)
        if not executable.is_file():
            destination = self._versions_dir() / version
            if destination.exists():
                raise CoreUpdateError("the installed Core is incomplete; remove it and retry")
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                await asyncio.to_thread(
                    stage_release,
                    release,
                    destination,
                    base_url=release_base_url(version),
                    fetch=self._fetch,
                )
            except CoreBundleError as exc:
                raise CoreUpdateError(str(exc)) from exc
        identity = installed_identity(version, self._app_dir)
        if identity is None or identity.version != version:
            raise CoreUpdateError("the installed Core is not the requested version")
        if not usable_with_builtin(identity, builtin):
            raise CoreUpdateError(
                "the Core's dictionary schema is not compatible with this installation"
            )
        selection = self.selection()
        previous = selection.previous if selection.version == version else selection.version
        write_selection(CoreSelection(version=version, previous=previous), self._selection_path())
        return self.state()

    def restore_builtin(self) -> CoreUpdateState:
        """Select the runtime shipped with the GUI; downloaded versions stay."""
        selection = self.selection()
        write_selection(
            CoreSelection(version=None, previous=selection.version),
            self._selection_path(),
        )
        return self.state()

    def rollback(self) -> CoreUpdateState:
        """Select the previous version, or the built-in when there is none."""
        selection = self.selection()
        target = selection.previous
        if target is None:
            return self.restore_builtin()
        builtin = self._builtin_identity()
        identity = installed_identity(target, self._app_dir)
        if builtin is None or identity is None or not usable_with_builtin(identity, builtin):
            raise CoreUpdateError("the previous Core version is not usable any more")
        write_selection(
            CoreSelection(version=target, previous=selection.version),
            self._selection_path(),
        )
        return self.state()
