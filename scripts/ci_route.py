#!/usr/bin/env python3
"""Plan Windows CI lanes for a pull request from its changed paths.

Reads the ``gh api .../pulls/<n>/files`` JSON array (``filename`` plus the
unified ``patch`` when the API provides one) and prints GitHub job outputs:
``lane``, ``run_test``, ``run_screenshots`` and ``run_package``.

Lanes (unioned when a pull request touches several layers):
- ``pure``: only no-Qt controller/manuscript/contract modules and the pure
  tests that ci.yml's ubuntu job already runs. No Windows lane at all.
- ``service``: non-UI service/config/contract-pin paths. Windows test only.
- ``ui``: UI modules, visual assets, the screenshot script and Qt UI tests.
  Windows test plus screenshots, no PyInstaller package.
- ``full``: startup, dependency, install, packaging or version paths, a
  ``KERNEL_SOURCE_COMMIT`` change, or anything unrecognised. Everything.

Push and workflow_dispatch runs never consult this script; ci.yml routes
them to the full lane directly, and release.yml calls windows-build.yml
without lane inputs, whose defaults are also the full lane.
"""
from __future__ import annotations

import json
import re
import sys

# Modules the ubuntu ``pure`` job exercises without PySide6/keyring: the
# test files listed there import the controller/manuscript stack, so a
# change confined to these paths is already covered on ubuntu. Anything
# pure-looking but not covered there (recovery, search_replace, knowledge)
# falls through to the service lane so its own tests still run on Windows.
PURE_PATHS = {
    "src/wuwaterm_client/document_controller.py",
    "src/wuwaterm_client/document_edits.py",
    "src/wuwaterm_client/manuscript.py",
    "src/wuwaterm_client/markdown_report.py",
    "src/wuwaterm_client/segment_records.py",
    "src/wuwaterm_client/segmentation.py",
    "src/wuwaterm_client/semantic.py",
    "src/wuwaterm_client/semantic_session.py",
    "src/wuwaterm_client/structure.py",
    "src/wuwaterm_client/targeted_review.py",
    "src/wuwaterm_client/termbase.py",
    "tests/test_document_controller.py",
    "tests/test_edit_transactions_contract.py",
    "tests/test_manuscript.py",
    "tests/test_manuscript_v3.py",
    "tests/test_manuscript_v4.py",
    "tests/test_manuscript_v5.py",
    "tests/test_layered_review_controller.py",
    "tests/test_structure_contract.py",
    "tests/test_segment_records.py",
    "tests/test_markdown_report.py",
    "tests/test_segmentation.py",
    "tests/test_semantic_contract.py",
    "tests/test_termbase_contract.py",
    "tests/test_pyinstaller_version_info.py",
}
PURE_PREFIXES = ("src/wuwaterm_client/document/",)

# Startup/dependency/install/packaging/version surface: a change here can
# only be proven by building the package and self-checking the EXE.
FULL_PATHS = {
    "pyproject.toml",
    "uv.lock",
    "WuwaTerm.spec",
    "build.ps1",
    "main.py",
    "MANIFEST.in",
    "src/wuwaterm_client/__init__.py",
    "src/wuwaterm_client/__main__.py",
    "src/wuwaterm_client/app.py",
    "scripts/check_python_artifacts.py",
    "scripts/pyinstaller_version_info.py",
    "scripts/ci_route.py",
    "scripts/ci_shards.py",
    "core-lock.json",
}
FULL_PREFIXES = (".github/",)

UI_PATHS = {
    "scripts/capture_workbench.py",
    "src/wuwaterm_client/theme.py",
    "src/wuwaterm_client/strings.py",
}
UI_PREFIXES = (
    "src/wuwaterm_client/ui/",
    "src/wuwaterm_client/resources/",
    "assets/",
)
UI_TEST_PATTERNS = (
    re.compile(r"^tests/test_.*(?:_ui|_view|_views)\.py$"),
    re.compile(r"^tests/test_(?:ui_|qt_|workbench_|workspace_|visual_|theme_|native_input)"),
    re.compile(r"^tests/test_(?:nextgen_workbench_regressions|layered_review_view|"
               r"manuscript_v3_view|manuscript_view|translate_view_status|"
               r"view_parity_with_main|view_sibling_consistency|file_continuity)\.py$"),
)

KERNEL_PIN_CHANGE = re.compile(r"^[+-].*KERNEL_SOURCE_COMMIT\s*=", re.M)

LANE_ORDER = ("pure", "service", "ui", "full")


# The paths-ignore set from ci.yml: a pull request that mixes docs with
# code still runs the workflow, and the docs must not widen its lane.
IGNORED_PATHS = {"README.md", "CHANGELOG.md"}
IGNORED_PREFIXES = ("docs/", "provenance/")


def classify(path: str, patch: str | None = None) -> str:
    """Return the narrowest lane that proves one changed path.

    ``patch=None`` means the diff text is unavailable (the API omitted it
    or paths came in on stdin): for the kernel-pin module that fails wide
    to the full lane instead of assuming the pin is untouched.
    """
    if (
        path in IGNORED_PATHS
        or (path.startswith("README.") and path.endswith(".md"))
        or path.startswith(IGNORED_PREFIXES)
    ):
        return "pure"
    if path in FULL_PATHS or path.startswith(FULL_PREFIXES):
        return "full"
    if path == "src/wuwaterm_client/segmentation.py" and (
        patch is None or KERNEL_PIN_CHANGE.search(patch)
    ):
        # The pin selects the native kernel in the packaged EXE; only the
        # package job's extracted --self-check proves that combination.
        return "full"
    if path in PURE_PATHS or path.startswith(PURE_PREFIXES):
        return "pure"
    if path in UI_PATHS or path.startswith(UI_PREFIXES) or any(p.match(path) for p in UI_TEST_PATTERNS):
        return "ui"
    if path == "contracts/sources.json" or path.startswith("contracts/"):
        # A cross-product pin must be proven against the pinned sources on
        # Windows too, but it does not change the packaged executable.
        return "service"
    if path.startswith("src/wuwaterm_client/") or path.startswith("tests/"):
        return "service"
    if path.startswith("scripts/"):
        return "full"
    # Unknown surface: widen to the full lane rather than guess.
    return "full"


def plan(changes: list[tuple[str, str | None]]) -> dict[str, str]:
    """Union the per-path lanes and expand them to routing outputs."""
    if not changes:
        return {"lane": "full", "run_test": "true", "run_screenshots": "true", "run_package": "true"}
    lane = LANE_ORDER[max(LANE_ORDER.index(classify(path, patch)) for path, patch in changes)]
    if lane == "pure":
        outputs = {"run_test": "false", "run_screenshots": "false", "run_package": "false"}
    elif lane == "service":
        outputs = {"run_test": "true", "run_screenshots": "false", "run_package": "false"}
    elif lane == "ui":
        outputs = {"run_test": "true", "run_screenshots": "true", "run_package": "false"}
    else:
        outputs = {"run_test": "true", "run_screenshots": "true", "run_package": "true"}
    return {"lane": lane, **outputs}


def load_changes(raw: str) -> list[tuple[str, str | None]]:
    """Parse one JSON array, or several concatenated (gh --paginate).

    A rename entry also contributes its ``previous_filename`` with the
    same patch, so renaming a high-impact path away cannot hide the old
    lane from the plan. ``patch`` stays ``None`` when the API omits it.
    """
    data: list[dict] = []
    decoder = json.JSONDecoder()
    text = raw.lstrip()
    while text:
        page, end = decoder.raw_decode(text)
        data.extend(page)
        text = text[end:].lstrip()
    changes: list[tuple[str, str | None]] = []
    for entry in data:
        changes.append((entry["filename"], entry.get("patch")))
        if entry.get("previous_filename"):
            changes.append((entry["previous_filename"], entry.get("patch")))
    return changes


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] != "-":
        changes = load_changes(open(argv[1], encoding="utf-8").read())
    else:
        changes = [(line.strip(), None) for line in sys.stdin if line.strip()]
    for key, value in plan(changes).items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
