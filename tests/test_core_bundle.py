"""The runtime Core bundle verifier stages only a fully verified release."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest

from wuwaterm_client import core_bundle

VERSION = "1.2.3"
SOURCE_COMMIT = "a" * 40
API_PROTOCOL = {"version": "v1", "local_control_version": "local-v1"}
DATA_CONTRACT = {"terms_schema_version": 3}


def _bundle_zip(inner_version: str = VERSION) -> bytes:
    inner = {
        "format": "wuwaterm-core-bundle-v1",
        "version": inner_version,
        "source_commit": SOURCE_COMMIT,
        "platform": core_bundle.WINDOWS_PLATFORM,
        "entrypoint": core_bundle.WINDOWS_ENTRYPOINT,
        "api_protocol": API_PROTOCOL,
        "data_contract": DATA_CONTRACT,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{core_bundle.ARCHIVE_ROOT}/{core_bundle.WINDOWS_ENTRYPOINT}", b"MZ")
        archive.writestr(f"{core_bundle.ARCHIVE_ROOT}/{core_bundle.INNER_MANIFEST_NAME}", json.dumps(inner))
    return buffer.getvalue()


def _release_files(inner_version: str = VERSION) -> dict[str, bytes]:
    data = _bundle_zip(inner_version)
    name = f"wuwaterm-core-{VERSION}-windows-x64.zip"
    manifest = {
        "manifest_version": 2,
        "dry_run": False,
        "tag": f"v{VERSION}",
        "version": VERSION,
        "source_commit": SOURCE_COMMIT,
        "api_protocol": API_PROTOCOL,
        "data_contract": DATA_CONTRACT,
        "core_bundles": {
            core_bundle.WINDOWS_PLATFORM: {
                "filename": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "entrypoint": core_bundle.WINDOWS_ENTRYPOINT,
            }
        },
    }
    files = {
        core_bundle.MANIFEST_NAME: json.dumps(manifest).encode(),
        core_bundle.CHECKSUMS_NAME: f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode(),
        name: data,
    }
    return files


def _fetch(files: dict[str, bytes]):
    def fetch(url: str) -> bytes:
        return files[url.rsplit("/", 1)[-1]]
    return fetch


def test_stage_release_publishes_a_verified_bundle(tmp_path):
    files = _release_files()
    release = core_bundle.fetch_release("https://example.invalid", fetch=_fetch(files))
    dest = tmp_path / "core"
    core_bundle.stage_release(release, dest, base_url="https://example.invalid", fetch=_fetch(files))
    assert (dest / core_bundle.WINDOWS_ENTRYPOINT).read_bytes() == b"MZ"
    assert (dest / core_bundle.INNER_MANIFEST_NAME).is_file()
    # The same-volume staging directory is gone: only the published runtime remains.
    assert [path.name for path in tmp_path.iterdir()] == ["core"]


def test_stage_release_refuses_a_bundled_manifest_that_differs(tmp_path):
    files = _release_files(inner_version="9.9.9")
    release = core_bundle.fetch_release("https://example.invalid", fetch=_fetch(files))
    dest = tmp_path / "core"
    with pytest.raises(core_bundle.CoreBundleError, match="bundled Core manifest"):
        core_bundle.stage_release(release, dest, base_url="https://example.invalid", fetch=_fetch(files))
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


def test_release_manifest_must_be_a_v2_release():
    files = _release_files()
    manifest = json.loads(files[core_bundle.MANIFEST_NAME])
    for bad in (
        {**manifest, "manifest_version": 1},
        {**manifest, "dry_run": True},
        {**manifest, "core_bundles": {}},
    ):
        with pytest.raises(core_bundle.CoreBundleError):
            core_bundle.release_from_manifest(json.dumps(bad).encode())
