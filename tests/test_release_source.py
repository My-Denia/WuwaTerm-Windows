"""Release source checks must reject mismatched or incomplete CI evidence."""
from __future__ import annotations

import copy
import importlib.util
import json
from zipfile import ZipFile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location("verify_ci_source", ROOT / "scripts" / "verify_ci_source.py")
assert spec and spec.loader
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)

SOURCE = "a" * 40
REPOSITORY = "My-Denia/WuwaTerm-Windows"


def record():
    run = {"workflow_id": 12, "path": ".github/workflows/ci.yml", "event": "push", "head_branch": "main",
           "head_sha": SOURCE, "status": "completed", "conclusion": "success",
           "repository": {"full_name": REPOSITORY}, "head_repository": {"full_name": REPOSITORY}}
    jobs = [{"name": name, "status": "completed", "conclusion": "success"} for name in sorted(verify.REQUIRED_JOBS)]
    return run, jobs


def test_valid_main_push_accepts_exact_source():
    run, jobs = record()
    verify.verify_record(run, jobs, REPOSITORY, SOURCE, 12)


def test_main_dispatch_run_for_the_exact_source_is_accepted():
    # ci.yml is dispatched on main for a documentation commit whose push run
    # was skipped; its head SHA still has to be the release source.
    run, jobs = record()
    run["event"] = "workflow_dispatch"
    verify.verify_record(run, jobs, REPOSITORY, SOURCE, 12)


def test_dispatch_run_for_another_commit_is_rejected():
    run, jobs = record()
    run["event"] = "workflow_dispatch"
    run["head_sha"] = "b" * 40
    with pytest.raises(ValueError):
        verify.verify_record(run, jobs, REPOSITORY, SOURCE, 12)


@pytest.mark.parametrize("field,value", [
    ("head_sha", "b" * 40), ("head_branch", "feature"), ("event", "pull_request"),
    ("event", "schedule"),
    ("conclusion", "failure"), ("status", "in_progress"), ("workflow_id", 13),
    ("path", ".github/workflows/other.yml"),
    ("repository", {"full_name": "other/repo"}), ("head_repository", {"full_name": "other/repo"}),
])
def test_untrusted_or_incomplete_run_is_rejected(field, value):
    run, jobs = record()
    run[field] = value
    with pytest.raises(ValueError):
        verify.verify_record(run, jobs, REPOSITORY, SOURCE, 12)


def test_missing_failed_and_ambiguous_jobs_are_rejected():
    run, jobs = record()
    cases = [jobs[:-1], copy.deepcopy(jobs), jobs + [copy.deepcopy(jobs[0])]]
    cases[1][0]["conclusion"] = "failure"
    for bad in cases:
        with pytest.raises(ValueError):
            verify.verify_record(run, bad, REPOSITORY, SOURCE, 12)


def test_package_receipt_requires_full_same_attempt_and_unique_artifact():
    run, _ = record()
    run.update(id=1, run_attempt=1)
    run["repository"]["id"] = run["head_repository"]["id"] = 2
    jobs = [{"name": name, "status": "completed", "conclusion": "success", "run_id": 1,
             "run_attempt": 1, "head_sha": SOURCE, "started_at": "2026-01-01T00:00:00Z",
             "completed_at": "2026-01-01T00:01:00Z"} for name in sorted(verify.FULL_PACKAGE_JOBS)]
    artifact = {"id": 3, "name": "windows-release-zip", "size_in_bytes": 100, "digest": "sha256:" + "b" * 64,
                "expired": False, "expires_at": "2999-01-01T00:00:00Z", "created_at": "2026-01-01T00:00:30Z",
                "updated_at": "2026-01-01T00:00:30Z", "workflow_run": {"id": 1, "repository_id": 2,
                "head_repository_id": 2, "head_branch": "main", "head_sha": SOURCE}}
    checked = lambda r, j, a: verify.package_artifact(r, j, a, REPOSITORY, SOURCE, 12, 1)
    assert checked(run, jobs, [artifact]) == artifact
    for bad_run, bad_jobs, bad_artifacts in (
        ({**run, "run_attempt": 2}, jobs, [artifact]),
        (run, [job for job in jobs if job["name"] != verify.PACKAGE_JOB], [artifact]),
        (run, [{**jobs[0], "run_attempt": 2}, *jobs[1:]], [artifact]),
        (run, jobs, [artifact, artifact]),
        (run, jobs, [{**artifact, "expired": True}]),
        (run, jobs, [{**artifact, "digest": None}]),
        (run, jobs, [{**artifact, "workflow_run": {**artifact["workflow_run"], "head_sha": "b"*40}}]),
        (run, jobs, [{**artifact, "created_at": "2025-01-01T00:00:00Z"}]),
    ):
        with pytest.raises(ValueError):
            checked(bad_run, bad_jobs, bad_artifacts)


def test_reused_package_rejects_wrong_bundled_component_identity(tmp_path):
    lock = {"version": "1.0.2", "source_commit": SOURCE, "kernel_version": "0.4.0",
            "windows_bundle": {"web_version": "1.0.4"}}
    package = tmp_path / "package.zip"
    for source, web in ((SOURCE, "1.0.4"), ("b" * 40, "1.0.4"), (SOURCE, "1.0.2")):
        with ZipFile(package, "w") as archive:
            archive.writestr("WuwaTerm/WuwaTerm.exe", b"gui")
            archive.writestr("WuwaTerm/core/wuwaterm-core.exe", b"core")
            archive.writestr("WuwaTerm/core/core-manifest.json", json.dumps({**lock, "source_commit": source,
                             "platform": "windows-x64", "entrypoint": "wuwaterm-core.exe"}))
            archive.writestr("WuwaTerm/core/web/workbench.json", json.dumps({"version": web}))
            archive.writestr("WuwaTerm/core/web/wasm/manifest.json", json.dumps(lock))
        if source == SOURCE and web == "1.0.4":
            verify.verify_package(package, lock)
        else:
            with pytest.raises(ValueError):
                verify.verify_package(package, lock)


def test_docs_only_commits_skip_the_windows_build_and_stay_dispatchable():
    """A documentation commit must not spend windows-latest minutes.

    A release bumps pyproject.toml and src/wuwaterm_client/__init__.py, which
    are not ignored, so this filter cannot hide a release source from CI.
    """
    workflow = yaml.load((ROOT / ".github" / "workflows" / "ci.yml").read_text(), Loader=yaml.BaseLoader)
    triggers = workflow["on"]
    ignored = {"README.md", "README.*.md", "CHANGELOG.md", "docs/**", "provenance/**"}

    assert triggers["push"]["branches"] == ["main"]
    assert set(triggers["push"]["paths-ignore"]) == ignored
    assert set(triggers["pull_request"]["paths-ignore"]) == ignored
    # Without this trigger a skipped documentation commit has no full run to
    # hand release.yml, and verify_ci_source.py could never accept one.
    assert "workflow_dispatch" in triggers


def test_windows_build_preserves_required_gate_and_release_artifacts():
    ci = yaml.load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    windows = yaml.load((ROOT / ".github" / "workflows" / "windows-build.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    release = yaml.load((ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    setup_action = yaml.load(
        (ROOT / ".github" / "actions" / "setup-windows-env" / "action.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )

    jobs = windows["jobs"]
    assert "build" in jobs
    gate = jobs["build"]
    other_jobs = set(jobs.keys()) - {"build"}
    assert set(gate["needs"]) == other_jobs
    assert len({job["name"] for job in jobs.values()}) == len(jobs)

    expected_required = {
        ci["jobs"]["pure"]["name"],
        f"{ci['jobs']['windows']['name']} / {gate['name']}",
    }
    assert expected_required == verify.REQUIRED_JOBS

    uploaded = {
        step["with"]["name"]
        for job in jobs.values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    }
    assert {"workbench-screenshots", "windows-release-zip"} <= uploaded
    release_download = next(
        step["with"]["name"]
        for step in release["jobs"]["draft"]["steps"]
        if str(step.get("uses", "")).startswith("actions/download-artifact@")
    )
    assert release_download in uploaded
    preflight, fallback, draft = (release["jobs"][name] for name in ("preflight", "windows", "draft"))
    stage = next(step for step in preflight["steps"] if step.get("id") == "stage")
    upload = next(step for step in preflight["steps"] if step.get("id") == "upload")
    assert "inputs.force_rebuild == false" in stage["if"] and "github.workflow_sha" in stage["if"]
    assert preflight["outputs"]["reuse"] == "${{ steps.upload.outcome == 'success' }}"
    assert upload["continue-on-error"] == "true" and fallback["if"] == "needs.preflight.outputs.reuse != 'true'"
    assert "inputs.dry_run == false" in draft["if"] and "needs.preflight.result == 'success'" in draft["if"]
    assert "needs.windows.result == 'success'" in draft["if"] and "needs.windows.result == 'skipped'" in draft["if"]
    downloads = {step["with"]["name"]: step["if"] for step in draft["steps"] if step.get("uses", "").startswith("actions/download-artifact@")}
    assert downloads == {"windows-release-zip": "needs.preflight.outputs.reuse != 'true'",
                         upload["with"]["name"]: "needs.preflight.outputs.reuse == 'true'"}

    package_setup = next(
        step for step in jobs["package"]["steps"] if step.get("uses") == "./.github/actions/setup-windows-env"
    )
    assert package_setup["with"]["use-cache"] == "false"
    assert setup_action["runs"]["using"] == "composite"