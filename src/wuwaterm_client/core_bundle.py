"""Verify and stage the official Windows Core bundle.

The desktop ships the Core runtime beside ``WuwaTerm.exe`` as the standalone
bundle published on the Core GitHub release, and a later update must be able
to replace it without trusting this repository's build checkout. This module
owns that verification chain:

* ``release-manifest.json`` (schema v2) names the Windows bundle - filename,
  SHA-256, size and entrypoint - beside the release's tag, version, source
  commit and API/data contracts;
* ``SHA256SUMS`` in the same release states exactly that digest for that
  filename;
* the ZIP has exactly that size and digest;
* ``core-manifest.json`` inside the ZIP repeats the release identity
  (version, source commit, API protocol, data contract) and names this
  platform and entrypoint.

:func:`stage_release` then publishes the verified tree with a same-volume
temporary directory and one rename, so a failed or interrupted verification
leaves no half-written ``core/`` behind.

This is the runtime half of the staging that used to live only in
``scripts/core_lock.py``. Nothing here reads a lock file or a repository pin:
the build checks its own pins before it calls in, while an installed
application can verify a newer release on its own. Compatibility with the
running client is deliberately not decided here - :class:`CoreRelease` carries
the release's ``api_protocol`` and ``data_contract`` so the caller can decide
whether to stage it.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .file_io import create_temp_dir

WINDOWS_PLATFORM = "windows-x64"
WINDOWS_ENTRYPOINT = "wuwaterm-core.exe"
MANIFEST_NAME = "release-manifest.json"
CHECKSUMS_NAME = "SHA256SUMS"
INNER_MANIFEST_NAME = "core-manifest.json"
ARCHIVE_ROOT = "wuwaterm-core"
MANIFEST_VERSION = 2
# The manifest's declared size is bounded before anything is fetched; the
# bytes actually downloaded are bounded by the fetcher the caller supplies.
MAX_BUNDLE_BYTES = 128 * 1024 * 1024
HEX64 = re.compile(r"[0-9a-f]{64}\Z")

FetchBytes = Callable[[str], bytes]


class CoreBundleError(ValueError):
    """An official Core bundle cannot be trusted or staged."""


@dataclass(frozen=True)
class CoreBundle:
    """One platform's Core bundle as the release manifest states it."""

    filename: str
    sha256: str
    size: int
    entrypoint: str


@dataclass(frozen=True)
class CoreRelease:
    """The verified identity of one Core release."""

    tag: str
    version: str
    source_commit: str
    api_protocol: Mapping[str, object]
    data_contract: Mapping[str, object]
    bundle: CoreBundle


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise CoreBundleError(f"the Core release manifest has no {name}")
    return value


def _mapping(value: object, name: str) -> dict[str, object]:
    if not isinstance(value, Mapping) or not value:
        raise CoreBundleError(f"the Core release manifest has no {name}")
    return dict(value)


def release_from_manifest(payload: bytes | str) -> CoreRelease:
    """Parse the v2 release manifest and return its Windows bundle identity.

    Only the manifest's own shape is checked here. Whether the release is the
    one this repository pins, or one this client can speak to, is the caller's
    decision; :func:`stage_release` needs nothing beyond this document.
    """
    try:
        document = json.loads(payload)
    except (TypeError, UnicodeError, ValueError) as exc:
        raise CoreBundleError("the Core release manifest is not JSON") from exc
    if not isinstance(document, Mapping):
        raise CoreBundleError("the Core release manifest is not a JSON object")
    if document.get("manifest_version") != MANIFEST_VERSION or document.get("dry_run") is not False:
        raise CoreBundleError("the Core release manifest is not a v2 release")
    tag = _text(document.get("tag"), "tag")
    version = _text(document.get("version"), "version")
    source_commit = _text(document.get("source_commit"), "source_commit")
    api_protocol = _mapping(document.get("api_protocol"), "api_protocol")
    data_contract = _mapping(document.get("data_contract"), "data_contract")
    bundles = document.get("core_bundles")
    if not isinstance(bundles, Mapping):
        raise CoreBundleError("the Core release manifest has no core bundles")
    entry = bundles.get(WINDOWS_PLATFORM)
    if not isinstance(entry, Mapping):
        raise CoreBundleError("the Core release manifest has no Windows Core bundle")
    filename = _text(entry.get("filename"), "Windows Core bundle filename")
    if filename in {".", ".."} or "/" in filename or "\\" in filename or not filename.endswith(".zip"):
        raise CoreBundleError("the Windows Core bundle filename is not a plain archive name")
    sha256 = entry.get("sha256")
    if not isinstance(sha256, str) or HEX64.fullmatch(sha256) is None:
        raise CoreBundleError("the Windows Core bundle SHA-256 is invalid")
    size = entry.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_BUNDLE_BYTES:
        raise CoreBundleError("the Windows Core bundle size is invalid")
    entrypoint = entry.get("entrypoint")
    if entrypoint != WINDOWS_ENTRYPOINT:
        raise CoreBundleError("the Windows Core bundle entrypoint is not the Core executable")
    return CoreRelease(
        tag=tag,
        version=version,
        source_commit=source_commit,
        api_protocol=api_protocol,
        data_contract=data_contract,
        bundle=CoreBundle(filename=filename, sha256=sha256, size=size, entrypoint=entrypoint),
    )


def fetch_release(base_url: str, *, fetch: FetchBytes) -> CoreRelease:
    """Read and validate ``base_url``'s release manifest."""
    return release_from_manifest(fetch(f"{base_url}/{MANIFEST_NAME}"))


def verify_runtime(root: Path, release: CoreRelease) -> None:
    """Check both freshly extracted and previously installed release identities."""
    bundle = release.bundle
    if not (root / bundle.entrypoint).is_file():
        raise CoreBundleError("the Windows Core bundle has no Core executable")
    try:
        inner = json.loads((root / INNER_MANIFEST_NAME).read_bytes())
    except (OSError, UnicodeError, ValueError) as exc:
        raise CoreBundleError("the bundled Core manifest cannot be read") from exc
    if not isinstance(inner, Mapping) or not (
        inner.get("platform") == WINDOWS_PLATFORM
        and inner.get("entrypoint") == bundle.entrypoint
        and all(
            inner.get(key) == getattr(release, key)
            for key in ("version", "source_commit", "api_protocol", "data_contract")
        )
    ):
        raise CoreBundleError("the bundled Core manifest differs from the release")


def stage_release(release: CoreRelease, dest: Path, *, base_url: str, fetch: FetchBytes) -> None:
    """Download, verify and atomically publish the release's Windows bundle.

    ``dest`` must not exist yet: this publishes a fresh runtime, it never
    replaces an installed one. The checksum file, the ZIP digest and size, the
    entrypoint and the bundled manifest are all verified inside a temporary
    directory on the destination's own volume before the single rename that
    makes the runtime visible.
    """
    if dest.exists():
        raise CoreBundleError("refusing to replace an installed Core")
    bundle = release.bundle
    try:
        checksums = fetch(f"{base_url}/{CHECKSUMS_NAME}").decode()
    except UnicodeError as exc:
        raise CoreBundleError("the Core checksum file is not text") from exc
    entries = [
        fields
        for fields in (line.split() for line in checksums.splitlines())
        if fields[-1:] == [bundle.filename]
    ]
    if entries != [[bundle.sha256, bundle.filename]]:
        raise CoreBundleError("the Windows Core checksum does not match the release manifest")
    data = fetch(f"{base_url}/{bundle.filename}")
    if len(data) != bundle.size or hashlib.sha256(data).hexdigest() != bundle.sha256:
        raise CoreBundleError("the Windows Core ZIP does not match the release manifest")
    try:
        temp = create_temp_dir(dest.parent, ".core-stage-")
        try:
            with ZipFile(BytesIO(data)) as archive:
                archive.extractall(temp)
                root = Path(temp) / ARCHIVE_ROOT
                verify_runtime(root, release)
                root.rename(dest)
        finally:
            shutil.rmtree(temp, ignore_errors=True)
    except CoreBundleError:
        raise
    except (BadZipFile, KeyError, OSError, TypeError, ValueError) as exc:
        raise CoreBundleError("cannot read or stage the Windows Core bundle") from exc
