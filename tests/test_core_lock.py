"""The Core release lock must agree with the repository pins and fail closed."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("core_lock", ROOT / "scripts" / "core_lock.py")
assert spec and spec.loader
core_lock = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core_lock)


def test_lock_check_pins_match_repository_references(tmp_path, capsys):
    lock = core_lock.load_lock(ROOT / "core-lock.json")
    assert lock["repository"] == "My-Denia/WuwaTerm"
    assert set(lock["native_kernels"]) == {"win_amd64", "manylinux"}

    assert core_lock.main(["--check"]) == 0
    assert "Verified Core lock" in capsys.readouterr().out

    def mutated(**changes):
        bad = json.loads(json.dumps(lock))
        bad.update(changes)
        return bad

    bad_path = tmp_path / "core-lock.json"
    bad_path.write_text(json.dumps(mutated(source_commit="0" * 40)), encoding="utf-8")
    assert core_lock.main(["--check", "--lock", str(bad_path)]) == 1

    # A wheel distribution version diverging from the runtime version is
    # legal only when the locked filenames/URLs follow the wheel version;
    # kernel_version itself must still match EXPECTED_KERNEL_VERSION.
    # Derive the divergent version from the lock actually under test so a
    # legitimate upgrade of either real version does not break this case.
    runtime_version = lock["kernel_version"]
    wheel_version = lock["kernel_wheel_version"]
    parts = [int(part) for part in wheel_version.split(".")]
    parts[-1] += 1
    divergent_version = ".".join(str(part) for part in parts)
    while divergent_version in {runtime_version, wheel_version}:
        parts[-1] += 1
        divergent_version = ".".join(str(part) for part in parts)
    divergent_wheel = json.loads(json.dumps(lock))
    divergent_wheel["kernel_wheel_version"] = divergent_version
    for entry in divergent_wheel["native_kernels"].values():
        entry["filename"] = entry["filename"].replace(f"-{wheel_version}-", f"-{divergent_version}-")
        entry["url"] = entry["url"].replace(f"-{wheel_version}-", f"-{divergent_version}-")
    validated = core_lock.validate_lock(divergent_wheel, ROOT)
    assert validated["kernel_version"] == runtime_version
    assert validated["kernel_wheel_version"] == divergent_version

    missing_wheel_version = json.loads(json.dumps(lock))
    del missing_wheel_version["kernel_wheel_version"]
    for bad in (
        mutated(source_commit="0" * 40),
        mutated(kernel_version="9.9.9"),
        mutated(kernel_wheel_version="9.9.9"),
        missing_wheel_version,
        mutated(windows_bundle={**lock["windows_bundle"], "size": True}),
        mutated(windows_bundle={**lock["windows_bundle"], "web_version": ""}),
        mutated(sha256="0" * 63),
        mutated(url=lock["url"].replace(lock["tag"], "v0.0.0")),
        mutated(native_kernels={"win_amd64": lock["native_kernels"]["win_amd64"]}),
    ):
        with pytest.raises(core_lock.LockError):
            core_lock.validate_lock(bad, ROOT)


def _wheel_bytes(name: str, version: str) -> bytes:
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode("utf-8")
    buffer = io.BytesIO()
    dist_info = f"{name.replace('-', '_')}-{version}.dist-info"
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{dist_info}/METADATA", metadata)
    return buffer.getvalue()


def _asset_lock():
    core_bytes = _wheel_bytes("wuwaterm", "1.2.3")
    # Wheel distribution version (0.4.1) deliberately diverges from the
    # runtime KERNEL_VERSION the lock still expects (0.4.0): filename and
    # METADATA must follow the wheel version, not the runtime one.
    kernel_bytes = _wheel_bytes("wuwaterm-text-kernel", "0.4.1")
    core_name = "wuwaterm-1.2.3-py3-none-any.whl"
    kernel_name = "wuwaterm_text_kernel-0.4.1-cp311-abi3-win_amd64.whl"
    lock = {
        "version": "1.2.3",
        "kernel_version": "0.4.0",
        "kernel_wheel_version": "0.4.1",
        "filename": core_name,
        "sha256": hashlib.sha256(core_bytes).hexdigest(),
        "url": "https://example.invalid/" + core_name,
        "native_kernels": {
            "win_amd64": {
                "filename": kernel_name,
                "sha256": hashlib.sha256(kernel_bytes).hexdigest(),
                "url": "https://example.invalid/" + kernel_name,
            }
        },
    }
    return lock, core_bytes, kernel_bytes


def test_download_rejects_mismatched_digest_and_unverified_cache(tmp_path):
    lock, core_bytes, kernel_bytes = _asset_lock()
    native = lock["native_kernels"]["win_amd64"]
    responses = {lock["url"]: core_bytes, native["url"]: kernel_bytes}

    bad = json.loads(json.dumps(lock))
    bad["sha256"] = "0" * 64
    mismatch = tmp_path / "mismatch"
    with pytest.raises(core_lock.LockError, match="SHA-256 mismatch"):
        core_lock.download_wheels(bad, "win_amd64", mismatch, fetch=lambda url: responses[url])
    assert not mismatch.exists()

    dirty = tmp_path / "dirty"
    dirty.mkdir()
    stale = dirty / "wuwaterm-0.27.0-py3-none-any.whl"
    stale.write_bytes(b"stale wheel")
    fetched = []
    with pytest.raises(core_lock.LockError, match="must be empty"):
        core_lock.download_wheels(
            lock,
            "win_amd64",
            dirty,
            fetch=lambda url: fetched.append(url) or responses[url],
        )
    assert fetched == []
    assert stale.read_bytes() == b"stale wheel"
    assert {entry.name for entry in dirty.iterdir()} == {stale.name}

    good = tmp_path / "good"
    paths = core_lock.download_wheels(lock, "win_amd64", good, fetch=lambda url: responses[url])
    assert {path.name for path in paths} == {lock["filename"], native["filename"]}
    reused = core_lock.download_wheels(
        lock,
        "win_amd64",
        good,
        reuse_verified=True,
        fetch=lambda url: pytest.fail("a verified cache must not download again"),
    )
    assert {path.name for path in reused} == {lock["filename"], native["filename"]}

    (good / native["filename"]).write_bytes(b"tampered")
    with pytest.raises(core_lock.LockError, match="SHA-256 mismatch"):
        core_lock.download_wheels(
            lock,
            "win_amd64",
            good,
            reuse_verified=True,
            fetch=lambda url: pytest.fail("a corrupted cache must not be repaired by downloading"),
        )

    # Correct SHA-256 but METADATA carrying the runtime version instead of
    # the wheel version is still rejected, and leaves no artifact behind.
    wrong_meta_bytes = _wheel_bytes("wuwaterm-text-kernel", lock["kernel_version"])
    wrong_meta_lock = json.loads(json.dumps(lock))
    wrong_meta_lock["native_kernels"]["win_amd64"]["sha256"] = hashlib.sha256(wrong_meta_bytes).hexdigest()
    wrong_meta_responses = {**responses, native["url"]: wrong_meta_bytes}
    wrong_meta = tmp_path / "wrong-meta"
    with pytest.raises(core_lock.LockError, match="wrong version"):
        core_lock.download_wheels(
            wrong_meta_lock,
            "win_amd64",
            wrong_meta,
            fetch=lambda url: wrong_meta_responses[url],
        )
    assert not wrong_meta.exists()

def _stage(lock, files, dest):
    """Stage with a recording fetch; return the asset names it fetched."""
    fetched = []

    def fetch(url):
        name = url.rsplit("/", 1)[-1]
        fetched.append(name)
        return files[name]

    with pytest.raises(core_lock.LockError):
        core_lock.stage_windows_bundle(lock, dest, fetch=fetch)
    assert not dest.exists()
    return fetched


def test_invalid_windows_release_never_publishes_a_runtime(tmp_path, make_windows_core_release):
    release = make_windows_core_release()
    lock = core_lock.load_lock()
    lock.update(
        tag=release.manifest["tag"],
        version=release.manifest["version"],
        source_commit=release.manifest["source_commit"],
        url=f"https://example.invalid/{release.name}",
        windows_bundle=dict(release.manifest["core_bundles"]["windows-x64"]),
    )
    dest = tmp_path / "core"

    # Only the locked source commit differs: nothing beyond the manifest is fetched.
    source = copy.deepcopy(lock)
    source["source_commit"] = "0" * 40
    assert _stage(source, release.files, dest) == ["release-manifest.json"]

    # Only the locked bundle digest differs.
    digest = copy.deepcopy(lock)
    digest["windows_bundle"]["sha256"] = "0" * 64
    assert _stage(digest, release.files, dest) == ["release-manifest.json"]

    # Only SHA256SUMS differs: the ZIP is checked after the checksum.
    checksums = dict(release.files)
    checksums["SHA256SUMS"] = f"{'0' * 64}  {release.name}\n".encode()
    assert _stage(lock, checksums, dest) == ["release-manifest.json", "SHA256SUMS"]

    # A different but valid ZIP of the same length is rejected by its digest.
    other = make_windows_core_release(executable=b"MY")
    assert len(other.data) == len(release.data)
    tampered = dict(release.files)
    tampered[release.name] = other.data
    assert _stage(lock, tampered, dest) == ["release-manifest.json", "SHA256SUMS", release.name]
