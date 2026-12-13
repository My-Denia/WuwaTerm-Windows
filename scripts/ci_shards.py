#!/usr/bin/env python3
"""Split the Windows test files into balanced shards by estimated cost.

Retires the byte-size heuristic: equal byte totals still produced uneven
pytest times (run 49078321342: 745,214 bytes in 55.33s against 744,959
bytes in 74.27s; other recent runs flipped which shard was slower), because
bytes do not price a Qt window, an offscreen event loop or a subprocess.
Each file is instead weighted by its test count, multiplied for files that
construct Qt widgets (conftest's autouse fixtures flush deferred deletions
and process events around every such test), plus a small subprocess term.
The greedy longest-processing-time assignment then minimises both the
total weight and the Qt weight per shard, keeping the two shared resources
(Qt/offscreen interaction and plain logic/IO) balanced in each shard.

``--durations=15`` in the workflow prints the slowest tests on every run;
recalibrate the multipliers here from that output when they drift.

Prints the selected shard's files space-separated on stdout (for the
workflow step to hand to pytest) and the per-shard weights on stderr.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

QT_MARKER = re.compile(r"PySide6|QApplication|QWidget|QMainWindow|\bqapp\b|\bqtbot\b")
TEST_DEF = re.compile(r"^\s*def test_", re.M)
SUBPROCESS_CALL = re.compile(r"subprocess\.\w+\(|Popen\(")

QT_TEST_WEIGHT = 3
SUBPROCESS_WEIGHT = 6
SIZE_TIEBREAK_DIVISOR = 32 * 1024


def file_weight(path: Path) -> tuple[int, bool]:
    """Return (estimated cost units, uses Qt) for one test file."""
    text = path.read_text(encoding="utf-8", errors="ignore")
    tests = len(TEST_DEF.findall(text))
    uses_qt = bool(QT_MARKER.search(text))
    weight = tests * (QT_TEST_WEIGHT if uses_qt else 1)
    weight += min(len(SUBPROCESS_CALL.findall(text)), 4) * SUBPROCESS_WEIGHT
    weight += path.stat().st_size // SIZE_TIEBREAK_DIVISOR
    return max(weight, 1), uses_qt


def shard_files(root: Path, total: int) -> list[list[Path]]:
    """Assign every test file to one of ``total`` balanced shards."""
    entries = []
    for path in sorted(root.rglob("test_*.py")):
        weight, uses_qt = file_weight(path)
        entries.append((path, weight, uses_qt))
    entries.sort(key=lambda entry: (-entry[1], entry[0].as_posix()))
    buckets: list[list[Path]] = [[] for _ in range(total)]
    totals = [0] * total
    qt_totals = [0] * total
    for path, weight, uses_qt in entries:
        idx = min(range(total), key=lambda i: (totals[i], qt_totals[i], len(buckets[i])))
        buckets[idx].append(path)
        totals[idx] += weight
        if uses_qt:
            qt_totals[idx] += weight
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
    all_files = [path for bucket in buckets for path in bucket]
    for index, bucket in enumerate(buckets, start=1):
        weights = [file_weight(path) for path in bucket]
        qt_weight = sum(w for w, is_qt in weights if is_qt)
        total_weight = sum(w for w, _ in weights)
        qt_files = sum(1 for _, is_qt in weights if is_qt)
        print(
            f"Shard {index}/{args.total}: {len(bucket)}/{len(all_files)} test files, "
            f"weight={total_weight} (qt={qt_weight} in {qt_files} files)",
            file=sys.stderr,
        )
    selected = buckets[args.shard - 1]
    assert selected, f"empty test shard {args.shard}/{args.total}"
    print(" ".join(sorted(path.as_posix() for path in selected)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
