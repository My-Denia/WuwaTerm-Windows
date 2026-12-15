"""The Core version choice: stable listing, compatibility and one pinned session."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from wuwaterm_client import core_updates


@pytest.fixture(autouse=True)
def _fresh_session():
    core_updates._reset_session_choice()
    yield
    core_updates._reset_session_choice()


def _protocol(**changes):
    return {
        "version": "v1",
        "min_client_protocol": "v1",
        "max_client_protocol": "v1",
        "local_control_version": "local-v1",
        **changes,
    }


def _identity(version: str, *, terms: int = 3, readable: int = 2) -> dict:
    return {
        "format": "wuwaterm-core-bundle-v1",
        "version": version,
        "source_commit": "a" * 40,
        "platform": "windows-x64",
        "entrypoint": core_updates.WINDOWS_ENTRYPOINT,
        "api_protocol": _protocol(),
        "data_contract": {"terms_schema_version": terms, "min_readable_terms_schema": readable},
    }


def _write_identity(root: Path, version: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / core_updates.INNER_MANIFEST_NAME).write_text(
        json.dumps(_identity(version)), encoding="utf-8"
    )


def _release_item(tag: str, *, draft: bool = False, prerelease: bool = False) -> dict:
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease}


def test_stable_versions_excludes_web_drafts_and_prereleases():
    payload = json.dumps([
        _release_item("v0.29.1"),
        _release_item("web-v0.9.1"),
        _release_item("v0.30.0", draft=True),
        _release_item("v0.31.0", prerelease=True),
        _release_item("v0.28.0"),
    ]).encode()
    assert [item.version for item in core_updates.stable_versions(payload)] == [
        "0.29.1",
        "0.28.0",
    ]


def test_a_core_must_speak_v1_and_local_v1():
    assert core_updates.speaks_client(_protocol())
    assert not core_updates.speaks_client(_protocol(local_control_version="local-v0"))
    assert not core_updates.speaks_client(
        _protocol(version="v2", min_client_protocol="v2", max_client_protocol="v2")
    )
    assert not core_updates.speaks_client(_protocol(max_client_protocol="v0"))


def test_data_contracts_must_overlap_in_both_directions():
    assert core_updates.data_ranges_overlap(
        {"terms_schema_version": 3, "min_readable_terms_schema": 2},
        {"terms_schema_version": 4, "min_readable_terms_schema": 3},
    )
    assert not core_updates.data_ranges_overlap(
        {"terms_schema_version": 3, "min_readable_terms_schema": 3},
        {"terms_schema_version": 5, "min_readable_terms_schema": 4},
    )
    assert not core_updates.data_ranges_overlap(
        {"terms_schema_version": 3},
        {"terms_schema_version": 3, "min_readable_terms_schema": 3},
    )


def test_selection_record_round_trips_and_never_trusts_bad_json(tmp_path):
    path = tmp_path / "core-selection.json"
    assert core_updates.read_selection(path) == core_updates.CoreSelection()
    core_updates.write_selection(
        core_updates.CoreSelection(version="1.2.3", previous=None), path
    )
    assert core_updates.read_selection(path) == core_updates.CoreSelection(version="1.2.3")
    path.write_text("{", encoding="utf-8")
    assert core_updates.read_selection(path) == core_updates.CoreSelection()
    path.write_text(
        json.dumps({"schema": 1, "version": "../escape", "previous": 7}), encoding="utf-8"
    )
    assert core_updates.read_selection(path) == core_updates.CoreSelection()


def test_session_choice_is_fixed_and_a_fallback_is_recorded(tmp_path, monkeypatch):
    app = tmp_path / "app"
    install = tmp_path / "install"
    runtime = app / "core-versions" / "1.2.3"
    runtime.mkdir(parents=True)
    (runtime / core_updates.WINDOWS_ENTRYPOINT).write_bytes(b"MZ")
    _write_identity(runtime, "1.2.3")
    _write_identity(install / "core", "1.0.0")
    monkeypatch.setattr(core_updates, "app_data_dir", lambda: app)
    monkeypatch.setattr(core_updates, "install_dir", lambda: install)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    core_updates.write_selection(core_updates.CoreSelection(version="1.2.3"))

    choice = core_updates.session_runtime()
    assert (choice.origin, choice.version) == ("selected", "1.2.3")
    assert choice.executable == runtime / core_updates.WINDOWS_ENTRYPOINT

    # A later record change cannot move a running session.
    core_updates.write_selection(core_updates.CoreSelection())
    assert core_updates.session_runtime().origin == "selected"

    core_updates.fallback_to_builtin("1.2.3")
    assert core_updates.session_runtime().origin == "builtin"
    assert core_updates.read_selection() == core_updates.CoreSelection(previous="1.2.3")


def test_install_records_only_a_verified_bundle(tmp_path, make_windows_core_release):
    release = make_windows_core_release()
    install = tmp_path / "install"
    _write_identity(install / "core", "1.0.0")
    service = core_updates.CoreUpdateService(
        app_dir=tmp_path / "app",
        install_root=install,
        fetch=lambda url: release.files[url.rsplit("/", 1)[-1]],
    )
    state = asyncio.run(service.install("1.2.3"))
    assert state.selected_version == "1.2.3"
    assert state.installed_versions == ("1.2.3",)
    assert (
        core_updates.versions_dir(tmp_path / "app") / "1.2.3" / core_updates.WINDOWS_ENTRYPOINT
    ).is_file()
    assert service.restore_builtin().selected_version is None
    assert service.rollback().selected_version == "1.2.3"


def test_install_keeps_the_old_choice_when_verification_fails(
    tmp_path, make_windows_core_release
):
    release = make_windows_core_release()
    files = dict(release.files)
    files["SHA256SUMS"] = f"{'0' * 64}  {release.name}\n".encode()
    install = tmp_path / "install"
    _write_identity(install / "core", "1.0.0")
    service = core_updates.CoreUpdateService(
        app_dir=tmp_path / "app",
        install_root=install,
        fetch=lambda url: files[url.rsplit("/", 1)[-1]],
    )
    with pytest.raises(core_updates.CoreUpdateError):
        asyncio.run(service.install("1.2.3"))
    assert service.selection() == core_updates.CoreSelection()
    assert not (core_updates.versions_dir(tmp_path / "app") / "1.2.3").exists()


def test_trial_allows_bootstrap_but_not_a_readiness_downgrade():
    full = core_updates.ReadinessFloor(terms=True, knowledge=True)
    empty = core_updates.ReadinessFloor(terms=False, knowledge=False)
    common = {
        "expected_version": "1.2.3",
        "reported_version": "1.2.3",
        "status_terms_ready": True,
        "status_knowledge_ready": True,
    }
    assert core_updates.trial_problem(**common, floor=full) is None
    assert core_updates.trial_problem(
        **{**common, "status_knowledge_ready": False}, floor=full
    ) == "the started Core cannot serve the existing knowledge base"
    assert core_updates.trial_problem(
        **{**common, "reported_version": "1.2.4"}, floor=full
    ) == "the started Core is not the selected version"
    assert core_updates.trial_problem(
        **{**common, "status_terms_ready": None}, floor=full
    ) == "the started Core reported no data status"
    assert core_updates.trial_problem(
        expected_version="1.2.3",
        reported_version="1.2.3",
        status_terms_ready=False,
        status_knowledge_ready=False,
        floor=empty,
    ) is None
