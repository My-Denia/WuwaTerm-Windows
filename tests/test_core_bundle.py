"""The runtime Core bundle verifier stages only a fully verified release."""
from __future__ import annotations

import json

import pytest

from wuwaterm_client import core_bundle


def test_stage_release_publishes_a_verified_bundle(tmp_path, make_windows_core_release):
    release = make_windows_core_release()
    parsed = core_bundle.fetch_release("https://example.invalid", fetch=release.fetch)
    dest = tmp_path / "core"
    core_bundle.stage_release(parsed, dest, base_url="https://example.invalid", fetch=release.fetch)
    assert (dest / core_bundle.WINDOWS_ENTRYPOINT).read_bytes() == b"MZ"
    assert (dest / core_bundle.INNER_MANIFEST_NAME).is_file()
    # The same-volume staging directory is gone: only the published runtime remains.
    assert [path.name for path in tmp_path.iterdir()] == ["core"]


def test_stage_release_refuses_a_bundled_manifest_that_differs(tmp_path, make_windows_core_release):
    release = make_windows_core_release(inner_version="9.9.9")
    parsed = core_bundle.fetch_release("https://example.invalid", fetch=release.fetch)
    dest = tmp_path / "core"
    with pytest.raises(core_bundle.CoreBundleError, match="bundled Core manifest"):
        core_bundle.stage_release(parsed, dest, base_url="https://example.invalid", fetch=release.fetch)
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


def test_release_manifest_must_be_a_v2_release(make_windows_core_release):
    manifest = make_windows_core_release().manifest
    for bad in (
        {**manifest, "manifest_version": 1},
        {**manifest, "dry_run": True},
        {**manifest, "core_bundles": {}},
    ):
        with pytest.raises(core_bundle.CoreBundleError):
            core_bundle.release_from_manifest(json.dumps(bad).encode())
