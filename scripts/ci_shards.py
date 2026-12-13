#!/usr/bin/env python3
"""Split the Windows test files into balanced shards by estimated cost.

Retires the byte-size heuristic: equal byte totals still produced uneven
pytest times (run 49078321342: 745,214 bytes in 55.33s against 744,959
bytes in 74.27s), because bytes do not price a Qt window, an offscreen
event loop or a subprocess. And the first weighted attempt still finished
68.54s against 47.47s (run 49096421991): its ``--durations=15`` output
shows why — two subprocess benchmark-CLI tests alone took 14.62s and
2.58s, and a regex over file text had priced nine pure files as Qt files
because their docstrings *mention* PySide6.

So each file is now priced from its AST: test-function count, a ×3
multiplier only for a real ``PySide6`` import or
``pytest.importorskip("PySide6")``, and 40 units per ``subprocess`` call
site (the observed subprocess tests cost ~1s each, while an ordinary
test costs hundredths of a second; the cap keeps call-site counting from
exploding on import-check helpers). The benchmark-script file carries a
measured floor from run 49096421991's slowest-15 (17.2s across two
tests); recalibrate both numbers from the ``--durations=15`` line that
every run now prints.

Assignment is two-phase longest-processing-time: Qt files first, then
the rest, each file going to the shard with the lowest (total weight,
Qt weight, file count) so far. That balances the Qt/offscreen resource
and the overall weight in every shard instead of trading one against
the other.

Prints the selected shard's files space-separated on stdout (for the
workflow step to hand to pytest) and the per-shard weights on stderr.
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

QT_TEST_WEIGHT = 3
SUBPROCESS_WEIGHT = 40
SUBPROCESS_CAP = 6
SIZE_TIEBREAK_DIVISOR = 32 * 1024

# Measured floor (cost units) for a file whose slowest tests dominate a
# shard beyond what call-site counting prices: run 49096421991 recorded
# 14.62s + 2.58s of subprocess benchmark-CLI tests in this one file.
MEASURED_WEIGHT_FLOOR = {
    "test_perf_benchmark_scripts.py": 200,
}

SUBPROCESS_MODULE = "subprocess"


def _is_pyside6_import(node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        return any(a.name == "PySide6" or a.name.startswith("PySide6.") for a in node.names)
    if isinstance(node, ast.ImportFrom):
        return bool(node.module and (node.module == "PySide6" or node.module.startswith("PySide6.")))
    return False


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _is_subprocess_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return func.value.id == SUBPROCESS_MODULE
    return isinstance(func, ast.Name) and func.id == "Popen"


def file_weight(path: Path) -> tuple[int, bool]:
    """Return (estimated cost units, uses Qt) for one test file.

    Qt use means an actual ``PySide6`` import or
    ``pytest.importorskip("PySide6")`` in the AST — docstrings, comments
    and string literals that merely mention Qt do not count, which keeps
    the pure contract files (several say "no PySide6" in their
    docstrings) at the plain per-test price.
    """
    tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    tests = 0
    subprocess_calls = 0
    uses_qt = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            tests += 1
        elif _is_pyside6_import(node):
            uses_qt = True
        elif isinstance(node, ast.Call):
            if (
                _call_name(node) == "importorskip"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "PySide6"
            ):
                uses_qt = True
            if _is_subprocess_call(node):
                subprocess_calls += 1
    weight = tests * (QT_TEST_WEIGHT if uses_qt else 1)
    weight += min(subprocess_calls, SUBPROCESS_CAP) * SUBPROCESS_WEIGHT
    weight += path.stat().st_size // SIZE_TIEBREAK_DIVISOR
    weight = max(weight, MEASURED_WEIGHT_FLOOR.get(path.name, 1))
    return weight, uses_qt


def shard_files(root: Path, total: int) -> list[list[tuple[Path, int, bool]]]:
    """Assign every test file to one of ``total`` balanced shards.

    Returns buckets of ``(path, weight, uses_qt)`` so callers can report
    the weights without re-reading the files.
    """
    entries = []
    for path in sorted(root.rglob("test_*.py")):
        weight, uses_qt = file_weight(path)
        entries.append((path, weight, uses_qt))
    buckets: list[list[tuple[Path, int, bool]]] = [[] for _ in range(total)]
    totals = [0] * total
    qt_totals = [0] * total

    def place(entry: tuple[Path, int, bool]) -> None:
        path, weight, uses_qt = entry
        idx = min(range(total), key=lambda i: (totals[i], qt_totals[i], len(buckets[i])))
        buckets[idx].append(entry)
        totals[idx] += weight
        if uses_qt:
            qt_totals[idx] += weight

    for uses_qt_phase in (True, False):
        phase = [entry for entry in entries if entry[2] is uses_qt_phase]
        for entry in sorted(phase, key=lambda e: (-e[1], e[0].as_posix())):
            place(entry)
    return buckets


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, required=True, help="1-based shard index")
    parser.add_argument("--total", type=int, default=2, help="number of shards")
    parser.add_argument("--root", type=Path, default=Path("tests"), help="test tree root")
    args = parser.parse_args(argv)
    if not 1 <= args.shard <= args.total:
        parser.error("--shard must be within 1..--total")
    buckets = shard_files(args.root, args.total)
    all_count = sum(len(bucket) for bucket in buckets)
    for index, bucket in enumerate(buckets, start=1):
        total_weight = sum(weight for _, weight, _ in bucket)
        qt_weight = sum(weight for _, weight, is_qt in bucket if is_qt)
        qt_files = sum(1 for _, _, is_qt in bucket if is_qt)
        print(
            f"Shard {index}/{args.total}: {len(bucket)}/{all_count} test files, "
            f"weight={total_weight} (qt={qt_weight} in {qt_files} files)",
            file=sys.stderr,
        )
    selected = [path for path, _, _ in buckets[args.shard - 1]]
    assert selected, f"empty test shard {args.shard}/{args.total}"
    print(" ".join(sorted(path.as_posix() for path in selected)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
