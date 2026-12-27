#!/usr/bin/env python3
"""Verify and stage the pinned Core runtime and editor wheels.

``core-lock.json`` is the trust root for the Windows runtime, Python wheel (``wuwaterm``)
and the compiled native text kernel (``_wuwaterm_text_kernel``). It names exact
GitHub Release assets and their SHA-256 digests; nothing here infers an artifact
from "latest".

``--check`` proves the lock is well formed and agrees with the repository's
other pins (``contracts/sources.json`` and the constants in
``src/wuwaterm_client/segmentation.py``). ``download`` fetches the locked wheels
and checks their SHA-256 and package metadata before writing them, so a
mismatch or partial download leaves no file to install. ``--reuse-verified``
also verifies the wheels already present in the destination instead of trusting
a cache restore.
"""
from __future__ import annotations

import argparse
import ast
from email.parser import BytesParser
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOCK = ROOT / "core-lock.json"
REPOSITORY = "My-Denia/WuwaTerm"
# Platform name used by the CLI -> wheel tag suffix locked for that platform.
PLATFORMS = {
    "win_amd64": "cp311-abi3-win_amd64",
    "manylinux": "cp311-abi3-manylinux_2_34_x86_64",
}
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+\Z")
MAX_ASSET_BYTES = 128 * 1024 * 1024


class LockError(ValueError):
    pass


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise LockError("Core wheel redirect is not HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise LockError(message)


def fetch_bytes(url: str) -> bytes:
    """Fetch one public release asset over HTTPS with a bounded size."""
    request = Request(
        url,
        headers={"Accept": "application/octet-stream", "User-Agent": "wuwaterm-client-core-lock/1"},
    )
    try:
        with build_opener(SafeRedirect()).open(request, timeout=30) as response:
            payload = response.read(MAX_ASSET_BYTES + 1)
    except HTTPError as exc:
        raise LockError(f"Core wheel download failed (HTTP {exc.code})") from exc
    except LockError:
        raise
    except (URLError, OSError, ValueError) as exc:
        raise LockError("Core wheel download failed or was inaccessible") from exc
    require(len(payload) <= MAX_ASSET_BYTES, "Core wheel download exceeds size limit")
    return payload


def canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def verify_wheel_bytes(data: bytes, sha256: str, package: str, version: str) -> None:
    """Reject bytes whose digest or wheel metadata is not the locked artifact."""
    if hashlib.sha256(data).hexdigest() != sha256:
        raise LockError(f"{package} wheel SHA-256 mismatch")
    try:
        with ZipFile(BytesIO(data)) as archive:
            metadata = [name for name in archive.namelist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", name)]
            require(len(metadata) == 1, f"{package} wheel metadata is invalid")
            fields = BytesParser().parsebytes(archive.read(metadata[0]))
    except LockError:
        raise
    except (BadZipFile, OSError, KeyError, ValueError) as exc:
        raise LockError(f"{package} wheel cannot be read") from exc
    require(canonical_name(fields.get("Name", "")) == canonical_name(package), f"{package} wheel has the wrong package name")
    require(fields.get("Version") == version, f"{package} wheel has the wrong version")


def segmentation_constants(root: Path = ROOT) -> dict[str, str]:
    path = root / "src" / "wuwaterm_client" / "segmentation.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as exc:
        raise LockError("cannot read segmentation pins") from exc
    values: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        name = node.targets[0].id
        if (
            name in {"KERNEL_SOURCE_COMMIT", "EXPECTED_KERNEL_VERSION"}
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            values[name] = node.value.value
    require(set(values) == {"KERNEL_SOURCE_COMMIT", "EXPECTED_KERNEL_VERSION"}, "segmentation pins are missing")
    return values


def validate_local_pins(lock: dict, root: Path = ROOT) -> None:
    try:
        sources = json.loads((root / "contracts" / "sources.json").read_text(encoding="utf-8"))
        core = sources["core"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise LockError("cannot read the pinned Core source in contracts/sources.json") from exc
    require(isinstance(core, dict) and core.get("repository") == lock["repository"], "Core repository differs from contracts/sources.json")
    require(core.get("commit") == lock["source_commit"], "Core commit differs from contracts/sources.json")
    constants = segmentation_constants(root)
    require(constants["KERNEL_SOURCE_COMMIT"] == lock["source_commit"], "Core commit differs from KERNEL_SOURCE_COMMIT")
    require(constants["EXPECTED_KERNEL_VERSION"] == lock["kernel_version"], "kernel version differs from EXPECTED_KERNEL_VERSION")


def validate_lock(lock: object, root: Path = ROOT) -> dict:
    require(isinstance(lock, dict), "Core lock must be a JSON object")
    require(lock.get("schema") == 1, "unsupported Core lock schema")
    require(lock.get("kind") == "github-release", "unsupported Core release kind")
    require(lock.get("repository") == REPOSITORY, "unexpected Core repository")
    version = lock.get("version")
    require(isinstance(version, str) and VERSION.fullmatch(version) is not None, "invalid Core version")
    tag = lock.get("tag")
    require(isinstance(tag, str) and tag == f"v{version}", "Core tag must match the pinned version")
    source_commit = lock.get("source_commit")
    require(isinstance(source_commit, str) and HEX40.fullmatch(source_commit) is not None, "invalid Core commit")
    kernel_version = lock.get("kernel_version")
    require(isinstance(kernel_version, str) and VERSION.fullmatch(kernel_version) is not None, "invalid native kernel version")
    # The wheel's distribution version can diverge from the runtime
    # KERNEL_VERSION it reports (e.g. a repackaged 0.4.1 wheel still
    # reporting 0.4.0); each field governs only its own surface.
    kernel_wheel_version = lock.get("kernel_wheel_version")
    require(isinstance(kernel_wheel_version, str) and VERSION.fullmatch(kernel_wheel_version) is not None, "invalid native kernel wheel version")
    filename = lock.get("filename")
    require(filename == f"wuwaterm-{version}-py3-none-any.whl", "unexpected Core wheel filename")
    sha256 = lock.get("sha256")
    require(isinstance(sha256, str) and HEX64.fullmatch(sha256) is not None, "invalid Core wheel SHA-256")
    base_url = f"https://github.com/{REPOSITORY}/releases/download/{tag}"
    require(lock.get("url") == f"{base_url}/{filename}", "unexpected Core wheel URL")
    native = lock.get("native_kernels")
    require(
        isinstance(native, dict) and set(native) == set(PLATFORMS),
        "native kernel lock must pin win_amd64 and manylinux",
    )
    for platform, platform_tag in PLATFORMS.items():
        entry = native.get(platform)
        require(
            isinstance(entry, dict) and set(entry) == {"filename", "sha256", "url"},
            f"invalid native kernel lock for {platform}",
        )
        expected_filename = f"wuwaterm_text_kernel-{kernel_wheel_version}-{platform_tag}.whl"
        require(entry.get("filename") == expected_filename, f"unexpected native kernel wheel filename for {platform}")
        entry_sha = entry.get("sha256")
        require(
            isinstance(entry_sha, str) and HEX64.fullmatch(entry_sha) is not None,
            f"invalid native kernel wheel SHA-256 for {platform}",
        )
        require(entry.get("url") == f"{base_url}/{expected_filename}", f"unexpected native kernel wheel URL for {platform}")
    bundle = lock.get("windows_bundle")
    require(isinstance(bundle, dict)
            and bundle.get("filename") == f"wuwaterm-core-{version}-windows-x64.zip"
            and isinstance(bundle.get("web_version"), str) and VERSION.fullmatch(bundle["web_version"]) is not None
            and bundle.get("entrypoint") == "wuwaterm-core.exe"
            and HEX64.fullmatch(str(bundle.get("sha256"))) is not None
            and type(bundle.get("size")) is int and 0 < bundle["size"] <= MAX_ASSET_BYTES,
            "invalid Windows Core bundle")
    validate_local_pins(lock, root)
    return lock


def load_lock(path: Path = DEFAULT_LOCK, root: Path = ROOT) -> dict:
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LockError("missing or invalid Core lock") from exc
    return validate_lock(lock, root)


def locked_assets(lock: dict, platform: str) -> list[dict[str, str]]:
    if platform not in PLATFORMS:
        raise LockError(f"unsupported native kernel platform: {platform}")
    try:
        native = lock["native_kernels"][platform]
        return [
            {
                "filename": lock["filename"],
                "url": lock["url"],
                "sha256": lock["sha256"],
                "package": "wuwaterm",
                "version": lock["version"],
            },
            {
                "filename": native["filename"],
                "url": native["url"],
                "sha256": native["sha256"],
                "package": "wuwaterm-text-kernel",
                "version": lock["kernel_wheel_version"],
            },
        ]
    except (KeyError, TypeError) as exc:
        raise LockError("Core lock is missing a required wheel entry") from exc


def verify_reused(lock: dict, platform: str, dest: Path) -> list[Path] | None:
    """Verify an already-present wheel set; return None when there is none."""
    assets = locked_assets(lock, platform)
    if dest.is_symlink():
        raise LockError("reused Core wheel path must not be a symlink")
    if not dest.exists():
        return None
    if not dest.is_dir():
        raise LockError("reused Core wheel path is not a directory")
    present = {entry.name for entry in dest.iterdir()}
    if not present:
        return None
    expected = {asset["filename"] for asset in assets}
    extra = sorted(present - expected)
    if extra:
        raise LockError("reused Core wheel directory holds unexpected entries: " + ", ".join(extra[:5]))
    if present != expected:
        raise LockError("reused Core wheels are incomplete")
    paths = []
    for asset in assets:
        path = dest / asset["filename"]
        if path.is_symlink() or not path.is_file():
            raise LockError("reused Core wheel is not a regular file: " + asset["filename"])
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise LockError("reused Core wheel cannot be read: " + asset["filename"]) from exc
        verify_wheel_bytes(data, asset["sha256"], asset["package"], asset["version"])
        paths.append(path)
    return paths


def download_wheels(
    lock: dict,
    platform: str,
    dest: Path,
    *,
    reuse_verified: bool = False,
    fetch=fetch_bytes,
) -> list[Path]:
    """Fetch and verify both locked wheels before writing either one to dest."""
    assets = locked_assets(lock, platform)
    if reuse_verified:
        reused = verify_reused(lock, platform, dest)
        if reused is not None:
            return reused
    if dest.is_symlink():
        raise LockError("Core wheel destination must not be a symlink")
    if dest.exists() and not dest.is_dir():
        raise LockError("Core wheel destination is not a directory")
    if dest.is_dir() and any(dest.iterdir()):
        raise LockError("Core wheel destination must be empty; use --reuse-verified to verify an existing wheel set")
    for asset in assets:
        target = dest / asset["filename"]
        if target.exists() or target.is_symlink():
            raise LockError("Core output file already exists: " + asset["filename"])
    # Verify every wheel before creating or writing anything under dest: a
    # digest mismatch must leave no installable artifact behind.
    verified: list[tuple[dict[str, str], bytes]] = []
    for asset in assets:
        data = fetch(asset["url"])
        require(isinstance(data, bytes), "Core wheel download returned no bytes")
        verify_wheel_bytes(data, asset["sha256"], asset["package"], asset["version"])
        verified.append((asset, data))
    dest.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[Path, Path]] = []
    placed: list[Path] = []
    try:
        for asset, data in verified:
            fd, temp_name = tempfile.mkstemp(prefix=".core-wheel-", dir=dest)
            temp_path = Path(temp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
            except BaseException:
                temp_path.unlink(missing_ok=True)
                raise
            staged.append((temp_path, dest / asset["filename"]))
        for temp_path, target in staged:
            os.replace(temp_path, target)
            placed.append(target)
    except BaseException:
        for temp_path, _ in staged:
            temp_path.unlink(missing_ok=True)
        for target in placed:
            target.unlink(missing_ok=True)
        raise
    return [dest / asset["filename"] for asset in assets]


def stage_windows_bundle(lock: dict, dest: Path, *, fetch=fetch_bytes) -> None:
    """Check the lock's pins, then stage the official Windows runtime.

    The verification and staging themselves live in the client package
    (``wuwaterm_client.core_bundle``) so the installed application can verify
    a newer release without a build checkout. This wrapper adds what only the
    build knows: the release must be the exact version, source and bundle the
    lock pins, and it must speak this client's local control protocol.

    The import is local on purpose: ``--check`` and ``download`` run in
    environments where the client package is not installed.
    """
    from wuwaterm_client import core_bundle

    try:
        base = lock["url"].rsplit("/", 1)[0]
        expected = core_bundle.CoreBundle(
            filename=lock["windows_bundle"]["filename"],
            sha256=lock["windows_bundle"]["sha256"],
            size=lock["windows_bundle"]["size"],
            entrypoint=lock["windows_bundle"]["entrypoint"],
        )
        tag, version, source_commit = lock["tag"], lock["version"], lock["source_commit"]
    except (KeyError, AttributeError, TypeError) as exc:
        raise LockError("Core lock is missing the Windows release pins") from exc
    try:
        release = core_bundle.fetch_release(base, fetch=fetch)
        require(release.tag == tag
                and release.version == version
                and release.source_commit == source_commit
                and release.api_protocol.get("local_control_version") == "local-v1",
                "Core manifest does not match the Windows lock")
        require(release.bundle == expected, "Windows Core bundle does not match the lock")
        core_bundle.stage_release(release, dest, base_url=base, fetch=fetch)
    except core_bundle.CoreBundleError as exc:
        raise LockError(str(exc)) from exc


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--check", action="store_true", help="verify the lock matches the repository pins")
    p.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    subparsers = p.add_subparsers(dest="command")
    download = subparsers.add_parser("download", help="download and verify the locked Core wheels")
    download.add_argument("--platform", choices=sorted(PLATFORMS), required=True)
    download.add_argument("--dest", type=Path, required=True)
    download.add_argument("--reuse-verified", action="store_true", help="verify and reuse wheels already present in --dest")
    download.add_argument("--lock", type=Path, default=argparse.SUPPRESS)
    stage = subparsers.add_parser("stage-windows", help="verify and stage the official runtime")
    stage.add_argument("--dest", type=Path, required=True)
    return p


def main(argv: list[str] | None = None) -> int:
    p = parser()
    args = p.parse_args(argv)
    if args.check and args.command is not None:
        p.error("--check cannot be combined with a staging command")
    if not args.check and args.command is None:
        p.error("specify --check, download or stage-windows")
    try:
        lock = load_lock(args.lock)
        if args.command == "stage-windows":
            stage_windows_bundle(lock, args.dest)
        elif args.command == "download":
            paths = download_wheels(lock, args.platform, args.dest, reuse_verified=args.reuse_verified)
            print("Verified Core wheels: " + ", ".join(path.name for path in paths))
        else:
            print(
                f"Verified Core lock: {lock['repository']} {lock['tag']} "
                f"({lock['source_commit']}) kernel {lock['kernel_version']} (wheel {lock['kernel_wheel_version']})"
            )
    except LockError as exc:
        print(f"Core lock verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
