"""CI lane routing and test sharding must widen, never narrow, by mistake.

These are plain-Python checks on scripts/ci_route.py and
scripts/ci_shards.py plus the workflow text that wires them in: the lane
plan is what decides whether a pull request pays for PyInstaller and
screenshots, so a router regression that silently drops a lane must fail
here instead of on a release.
"""
from __future__ import annotations

import ast
import importlib.util
import itertools
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


route = _load("ci_route")
shards = _load("ci_shards")


def plan(*paths: str):
    return route.plan([(path, "") for path in paths])


def test_pure_only_change_needs_no_windows_lane():
    result = plan(
        "src/wuwaterm_client/document_controller.py",
        "src/wuwaterm_client/manuscript.py",
        "tests/test_manuscript.py",
    )
    assert result == {
        "lane": "pure",
        "run_test": "false",
        "run_screenshots": "false",
        "run_package": "false",
    }


def test_ui_change_runs_windows_tests_and_screenshots_without_package():
    result = plan("src/wuwaterm_client/ui/main_window.py", "assets/icon.svg")
    assert result["lane"] == "ui"
    assert result["run_test"] == result["run_screenshots"] == "true"
    assert result["run_package"] == "false"


def test_qt_ui_test_change_takes_the_ui_lane():
    assert plan("tests/test_ui_smoke.py")["lane"] == "ui"
    assert plan("tests/test_manuscript_view.py")["lane"] == "ui"


def test_service_change_runs_windows_tests_only():
    for path in (
        "src/wuwaterm_client/api.py",
        "src/wuwaterm_client/config.py",
        "src/wuwaterm_client/credentials.py",
        "src/wuwaterm_client/services/translation_runner.py",
        "src/wuwaterm_client/translation_memory.py",
        "contracts/sources.json",
    ):
        result = plan(path)
        assert result["lane"] == "service", path
        assert result["run_test"] == "true"
        assert result["run_screenshots"] == result["run_package"] == "false"


def test_startup_dependency_and_packaging_changes_run_the_full_lane():
    for path in (
        "src/wuwaterm_client/app.py",
        "src/wuwaterm_client/__init__.py",
        "main.py",
        "pyproject.toml",
        "uv.lock",
        "WuwaTerm.spec",
        "build.ps1",
        "scripts/check_python_artifacts.py",
        "core-lock.json",
        ".github/workflows/ci.yml",
        "scripts/ci_route.py",
    ):
        assert plan(path)["lane"] == "full", path


def test_kernel_pin_change_in_segmentation_takes_the_full_lane():
    patch = (
        '-KERNEL_SOURCE_COMMIT = "' + "a" * 40 + '"\n'
        '+KERNEL_SOURCE_COMMIT = "' + "b" * 40 + '"'
    )
    result = route.plan([("src/wuwaterm_client/segmentation.py", patch)])
    assert result["lane"] == "full"
    assert result["run_package"] == "true"
    ordinary = route.plan([("src/wuwaterm_client/segmentation.py", "+# comment")])
    assert ordinary["lane"] == "pure"


def test_docs_changes_never_widen_the_lane():
    assert plan("docs/guide.md", "README.md", "src/wuwaterm_client/manuscript.py")["lane"] == "pure"
    assert plan("docs/guide.md", "src/wuwaterm_client/ui/main_window.py")["lane"] == "ui"


def test_mixed_and_unknown_changes_widen_to_the_widest_lane():
    assert plan("src/wuwaterm_client/manuscript.py", "src/wuwaterm_client/ui/main_window.py")["lane"] == "ui"
    assert plan("src/wuwaterm_client/api.py", "src/wuwaterm_client/ui/main_window.py")["lane"] == "ui"
    assert plan("totally/new/surface.py")["lane"] == "full"
    assert route.plan([])["lane"] == "full"


def test_paginated_file_lists_parse_as_one_change_set():
    raw = '[{"filename": "src/wuwaterm_client/api.py"}][{"filename": "tests/test_api.py"}]'
    assert route.load_changes(raw) == [
        ("src/wuwaterm_client/api.py", None),
        ("tests/test_api.py", None),
    ]


def test_renamed_entry_keeps_its_previous_path_in_the_plan():
    raw = json.dumps([{
        "filename": "src/wuwaterm_client/renamed_entry.py",
        "previous_filename": "src/wuwaterm_client/app.py",
        "patch": "+rename",
    }])
    changes = route.load_changes(raw)
    assert ("src/wuwaterm_client/app.py", "+rename") in changes
    assert route.plan(changes)["lane"] == "full"


def test_missing_patch_on_the_kernel_module_fails_wide():
    changes = route.load_changes('[{"filename": "src/wuwaterm_client/segmentation.py"}]')
    assert changes == [("src/wuwaterm_client/segmentation.py", None)]
    assert route.plan(changes)["lane"] == "full"
    assert route.plan([("src/wuwaterm_client/segmentation.py", None)])["lane"] == "full"


def test_shards_partition_every_test_file_once_and_balance_total_and_qt_weight():
    buckets = shards.shard_files(ROOT / "tests", 2)
    flat = [path for bucket in buckets for path, _, _ in bucket]
    assert len(flat) == len(set(flat))
    assert set(flat) == set((ROOT / "tests").rglob("test_*.py"))
    assert all(buckets)

    totals, qt_totals, slow_totals = [], [], []
    for bucket in buckets:
        totals.append(sum(weight for _, weight, _ in bucket))
        qt_totals.append(sum(weight for _, weight, is_qt in bucket if is_qt))
        slow_totals.append(sum(shards.MIN_FILE_WEIGHT.get(path.name, 0) for path, _, _ in bucket))
    assert sum(slow_totals) == sum(shards.MIN_FILE_WEIGHT.values())
    assert max(slow_totals) - min(slow_totals) <= max(shards.MIN_FILE_WEIGHT.values())
    for pair in (totals, qt_totals):
        lighter, heavier = min(pair), max(pair)
        assert heavier <= lighter * 1.25, pair


def test_qt_detection_uses_real_imports_not_docstring_mentions(tmp_path):
    pure = tmp_path / "test_docstring_only.py"
    pure.write_text(
        '"""No PySide6 here: QApplication, QWidget, qapp mentioned only."""\n'
        "def test_one():\n    assert 'PySide6' in 'PySide6'\n",
        encoding="utf-8",
    )
    weight, uses_qt = shards.file_weight(pure)
    assert uses_qt is False
    assert weight == 1

    guarded = tmp_path / "test_guarded.py"
    guarded.write_text(
        "import pytest\npytest.importorskip('PySide6')\n"
        "def test_one():\n    assert True\n",
        encoding="utf-8",
    )
    assert shards.file_weight(guarded) == (3, True)

    local = tmp_path / "test_local_import.py"
    local.write_text(
        "def test_one():\n    from PySide6.QtWidgets import QWidget  # noqa: F401\n",
        encoding="utf-8",
    )
    assert shards.file_weight(local) == (3, True)


def test_workflows_wire_the_plan_without_breaking_release_gates():
    ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    windows = yaml.load(
        (ROOT / ".github/workflows/windows-build.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )
    release = yaml.load(
        (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )

    # The reusable workflow defaults to the full lane, so release.yml —
    # which passes no routing inputs — still builds and packages.
    inputs = windows["on"]["workflow_call"]["inputs"]
    for lane_input in ("run_test", "run_screenshots", "run_package"):
        assert inputs[lane_input]["type"] == "boolean"
        assert inputs[lane_input]["default"] == "true"
    assert set(release["jobs"]["windows"]["with"]) == {"source_commit"}

    # ci.yml forwards the routed lanes to the Windows workflow.
    forwarded = ci["jobs"]["windows"]["with"]
    assert set(forwarded) == {"source_commit", "run_test", "run_screenshots", "run_package"}
    assert ci["jobs"]["windows"]["needs"] == "route"

    # The summary gate keeps its release-visible name and checks every
    # needed job, allowing only routed-out jobs to be skipped.
    gate = windows["jobs"]["build"]
    assert gate["name"] == "build and test"
    assert set(gate["needs"]) == set(windows["jobs"]) - {"build"}


@pytest.mark.parametrize("job,input_name", [
    ("test", "run_test"),
    ("screenshots", "run_screenshots"),
    ("package", "run_package"),
])
def test_each_windows_lane_job_is_routable(job, input_name):
    windows = yaml.load(
        (ROOT / ".github/workflows/windows-build.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )
    assert windows["jobs"][job]["if"] == "${{ inputs." + input_name + " }}"


def _eval_github_bool_expr(expr: str, inputs: dict[str, bool]) -> bool:
    """Evaluate a GitHub Actions boolean ``${{ ... }}`` expression over ``inputs.*``."""
    match = re.fullmatch(r"\$\{\{\s*(.+?)\s*\}\}", expr.strip())
    assert match is not None, f"expected a GitHub Actions expression, got {expr!r}"
    py_expr = re.sub(r"\binputs\.([a-zA-Z0-9_]+)\b", r"\1", match.group(1))
    py_expr = py_expr.replace("||", " or ").replace("&&", " and ").replace("!", " not ")
    tree = ast.parse(py_expr, mode="eval")

    def _eval(node: ast.AST) -> bool:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.BoolOp):
            values = [_eval(child) for child in node.values]
            if isinstance(node.op, ast.Or):
                return any(values)
            if isinstance(node.op, ast.And):
                return all(values)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not _eval(node.operand)
        if isinstance(node, ast.Name) and node.id in inputs:
            return inputs[node.id]
        raise AssertionError(f"unsupported expression node in {expr!r}: {ast.dump(node)}")

    return _eval(tree)


def test_core_wheels_job_runs_for_any_windows_lane():
    windows = yaml.load(
        (ROOT / ".github/workflows/windows-build.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )
    condition = windows["jobs"]["core-wheels"]["if"]
    for run_test, run_screenshots, run_package in itertools.product((False, True), repeat=3):
        expected = run_test or run_screenshots or run_package
        actual = _eval_github_bool_expr(
            condition,
            {
                "run_test": run_test,
                "run_screenshots": run_screenshots,
                "run_package": run_package,
            },
        )
        assert actual is expected, (
            f"core-wheels condition {condition!r} evaluated to {actual} for "
            f"run_test={run_test}, run_screenshots={run_screenshots}, run_package={run_package}"
        )


def test_ci_consumes_verified_core_release_wheels_without_compiling_rust():
    """Regular CI must download the locked Core release wheels, not rebuild them."""
    ci_text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    windows_text = (ROOT / ".github/workflows/windows-build.yml").read_text(encoding="utf-8")
    for text in (ci_text, windows_text):
        assert "dtolnay/rust-toolchain" not in text
        assert "maturin" not in text
        assert "python -m build --wheel" not in text
    assert "scripts/core_lock.py --check" in ci_text
    assert "scripts/core_lock.py download --platform manylinux" in ci_text
    assert "scripts/core_lock.py --check" in windows_text
    assert "scripts/core_lock.py download --platform win_amd64" in windows_text

    windows = yaml.load(windows_text, Loader=yaml.BaseLoader)
    jobs = windows["jobs"]
    for job in ("test", "screenshots", "package"):
        assert jobs[job]["needs"] == "core-wheels"
        downloads = [
            step
            for step in jobs[job]["steps"]
            if str(step.get("uses", "")).startswith("actions/download-artifact@")
        ]
        assert [step["with"]["name"] for step in downloads] == ["windows-core-wheels"]
