#!/usr/bin/env python3
"""Require successful main CI for the exact source of a release.

A push run is the normal receipt. A manual dispatch run on main qualifies when
its head SHA is that same source and every required job succeeded: ci.yml
accepts workflow_dispatch so a documentation commit that skipped its push run
can still be released with full CI evidence.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import BadZipFile, ZipFile

SHA = re.compile(r"[0-9a-f]{40}\Z")
TRUSTED_EVENTS = {"push", "workflow_dispatch"}
REQUIRED_JOBS = {"Pure manuscript contract", "Windows build and contracts / build and test"}
PACKAGE_JOB = "Windows build and contracts / package"
FULL_PACKAGE_JOBS = REQUIRED_JOBS | {"Route CI lanes", PACKAGE_JOB} | {
    f"Windows build and contracts / {name}" for name in ("Core wheels", "screenshots", "test (1/2)", "test (2/2)")
}
MAX_PACKAGE_BYTES = 256 * 1024 * 1024


def verify_record(run: dict, jobs: list[dict], repository: str, source: str, workflow_id: int) -> None:
    def require(condition: bool, message: str) -> None:
        if not condition:
            raise ValueError(message)

    require(bool(SHA.fullmatch(source)), "source must be a full commit SHA")
    require(run.get("workflow_id") == workflow_id, "wrong workflow")
    require(run.get("path", "").split("@", 1)[0] == ".github/workflows/ci.yml", "wrong workflow path")
    require(run.get("event") in TRUSTED_EVENTS and run.get("head_branch") == "main",
            "not a main push or dispatch run")
    require(run.get("head_sha") == source, "CI source does not match release source")
    require(run.get("status") == "completed" and run.get("conclusion") == "success", "CI did not succeed")
    for field in ("repository", "head_repository"):
        require((run.get(field) or {}).get("full_name", "").lower() == repository.lower(), "wrong repository")
    by_name = {job.get("name"): job for job in jobs}
    require(len(by_name) == len(jobs), "ambiguous job names")
    require(REQUIRED_JOBS <= by_name.keys(), "missing required job")
    for job in jobs:
        require(job.get("status") == "completed" and job.get("conclusion") == "success", "incomplete or failed CI job")


def gh_json(*args: str):
    return json.loads(subprocess.check_output(["gh", "api", *args], text=True))


def verify_source(source: str, run_id: str | None = None) -> int:
    if not SHA.fullmatch(source):
        raise ValueError("source must be a full commit SHA")
    repository = os.environ["GH_REPO"]
    workflow = gh_json(f"repos/{repository}/actions/workflows/ci.yml")
    if run_id:
        if not run_id.isdecimal() or int(run_id) <= 0:
            raise ValueError("run ID must be a positive integer")
        candidates = [int(run_id)]
    else:
        # Only push runs are looked up automatically. A dispatch run has to be
        # supplied by ID: its head SHA is the main tip when it was dispatched.
        result = gh_json(f"repos/{repository}/actions/workflows/ci.yml/runs", "--method", "GET",
                         "-f", "branch=main", "-f", "event=push", "-f", f"head_sha={source}",
                         "-F", "per_page=100")
        candidates = [item["id"] for item in result["workflow_runs"]]
    errors = []
    for candidate in candidates:
        try:
            run = gh_json(f"repos/{repository}/actions/runs/{candidate}")
            if run.get("id") != candidate:
                raise ValueError("wrong run ID")
            pages = gh_json(f"repos/{repository}/actions/runs/{candidate}/jobs?per_page=100", "--paginate", "--slurp")
            jobs = [job for page in pages for job in page["jobs"]]
            verify_record(run, jobs, repository, source, workflow["id"])
            return candidate
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
            errors.append(f"{candidate}: {exc}")
    raise ValueError("No successful main push or dispatch CI for the exact source"
                     " (pass the dispatch run ID as the second argument if that is the only run): "
                     + ("; ".join(errors) or "no matching run"))


def package_artifact(run: dict, jobs: list[dict], artifacts: list[dict], repository: str,
                     source: str, workflow_id: int, run_id: int) -> dict:
    verify_record(run, jobs, repository, source, workflow_id)
    if (run.get("id") != run_id or run.get("run_attempt") != 1
            or not FULL_PACKAGE_JOBS <= {job.get("name") for job in jobs}
            or any(job.get("run_id") != run_id or job.get("run_attempt") != 1
                   or job.get("head_sha") != source for job in jobs)):
        raise ValueError("package needs an unambiguous full CI attempt")
    matches = [item for item in artifacts if item.get("name") == "windows-release-zip"]
    if len(matches) != 1:
        raise ValueError("missing or ambiguous package artifact")
    item = matches[0]
    repo_id = run["repository"]["id"]
    if (item.get("workflow_run") != {"id": run_id, "repository_id": repo_id,
                                     "head_repository_id": repo_id, "head_branch": "main", "head_sha": source}
            or item.get("expired") is not False
            or datetime.fromisoformat(item["expires_at"]) <= datetime.now(timezone.utc)
            or not isinstance(item.get("id"), int) or item["id"] <= 0
            or not 0 < item.get("size_in_bytes", 0) <= MAX_PACKAGE_BYTES
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("digest") or "")):
        raise ValueError("package artifact identity, age or digest is invalid")
    package = next(job for job in jobs if job["name"] == PACKAGE_JOB)
    if not package["started_at"] <= item["created_at"] <= item["updated_at"] <= package["completed_at"]:
        raise ValueError("artifact not produced within the successful package job")
    return item


def verify_package(path: Path, lock: dict) -> None:
    with ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or archive.testzip() is not None:
            raise ValueError("invalid package archive")
        for name in ("WuwaTerm/WuwaTerm.exe", "WuwaTerm/core/wuwaterm-core.exe"):
            if not archive.getinfo(name).file_size:
                raise ValueError("missing executable")
        core = json.loads(archive.read("WuwaTerm/core/core-manifest.json"))
        web = json.loads(archive.read("WuwaTerm/core/web/workbench.json"))
        wasm = json.loads(archive.read("WuwaTerm/core/web/wasm/manifest.json"))
        if (core.get("platform") != "windows-x64" or core.get("entrypoint") != "wuwaterm-core.exe"
                or web.get("version") != lock["windows_bundle"]["web_version"]
                or any(manifest.get("version") != lock["version"] for manifest in (core, wasm))
                or any(manifest.get("source_commit") != lock["source_commit"] for manifest in (core, wasm))
                or wasm.get("kernel_version") != lock["kernel_version"]):
            raise ValueError("bundled Core/Web identity differs from source lock")


def stage_package(source: str, control: str, run_id: int, version: str, destination: Path) -> str:
    # Reuse is intentionally narrower than releasing an arbitrary main ancestor.
    if source != control or subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() != source:
        raise ValueError("release control does not match source")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("invalid package version")
    repository = os.environ["GH_REPO"]
    workflow = gh_json(f"repos/{repository}/actions/workflows/ci.yml")
    endpoint = f"repos/{repository}/actions/runs/{run_id}"
    run = gh_json(endpoint)
    jobs = gh_json(f"{endpoint}/jobs?per_page=100")
    artifacts = gh_json(f"{endpoint}/artifacts?per_page=100")
    if jobs["total_count"] != len(jobs["jobs"]) or artifacts["total_count"] != len(artifacts["artifacts"]):
        raise ValueError("cannot prove a complete job and artifact inventory")
    item = package_artifact(run, jobs["jobs"], artifacts["artifacts"], repository, source, workflow["id"], run_id)
    name = f"WuwaTerm-{version}-windows-x64.zip"
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        outer, inner = Path(temp) / "provider.zip", Path(temp) / name
        with outer.open("wb") as output:
            subprocess.run(["gh", "api", f"repos/{repository}/actions/artifacts/{item['id']}/zip"],
                           stdout=output, check=True, timeout=180)
        with outer.open("rb") as downloaded:
            digest = hashlib.file_digest(downloaded, "sha256").hexdigest()
        if outer.stat().st_size != item["size_in_bytes"] or "sha256:" + digest != item["digest"]:
            raise ValueError("provider artifact digest or size mismatch")
        with ZipFile(outer) as archive:
            if archive.namelist() != [name] or not 0 < archive.getinfo(name).file_size <= MAX_PACKAGE_BYTES:
                raise ValueError("unexpected package artifact contents")
            with archive.open(name) as package, inner.open("wb") as output:
                shutil.copyfileobj(package, output)
        verify_package(inner, json.loads(Path("core-lock.json").read_text(encoding="utf-8")))
        # The run could have been rerun while downloading; never adopt a mixed attempt.
        latest = gh_json(endpoint)
        if latest.get("run_attempt") != 1 or latest.get("conclusion") != "success" or latest.get("status") != "completed":
            raise ValueError("CI attempt changed during package download")
        with inner.open("rb") as package:
            digest = hashlib.file_digest(package, "sha256").hexdigest()
        destination.mkdir()
        inner.replace(destination / name)
    print(f"Verified package artifact {item['id']} from CI run {run_id}", file=sys.stderr)
    return digest


def main() -> int:
    if len(sys.argv) == 7 and sys.argv[1] == "--stage-package":
        try:
            print(stage_package(sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5], Path(sys.argv[6])))
            return 0
        except (OSError, ValueError, KeyError, TypeError, BadZipFile, subprocess.SubprocessError) as exc:
            print(f"Verified package unavailable: {exc}", file=sys.stderr)
            return 1
    if len(sys.argv) not in (2, 3):
        print("usage: verify_ci_source.py SOURCE_SHA [RUN_ID]", file=sys.stderr)
        return 2
    try:
        run_id = verify_source(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else None)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        print(f"CI source verification failed: {exc}", file=sys.stderr)
        return 1
    print(f"CI run {run_id} validated source {sys.argv[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
