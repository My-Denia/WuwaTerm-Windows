"""Cross-revision offline performance benchmark for WuwaTerm Windows workbench.

Measures workbench interactivity, memory, CPU, and incremental Model/View
update scope under identical methodology and deterministic synthetic fixtures
across two revisions (e.g. ``bd239c7`` before D2 vs ``HEAD``):

1. Cold start (subprocess import + Qt/theme init + ``MainWindow`` ready + CPU)
2. Idle RSS & peak memory (independent no-``tracemalloc`` RSS/PeakRSS & ``tracemalloc``)
3. Typing latency by segment tier (500 / 1000 / 2000 segments keystroke & sync P50/P95 + CPU)
4. Large manuscript list refresh by tier (segment/term load, filter cycle, widget bulk/filter + CPU)
5. Scroll performance by tier (500 / 1000 / 2000 rows viewport scroll + jumps + resize + CPU)
6. Draft recovery (500-segment v5 ``draft.json`` deserialization & workbench restore)
7. D2 incremental update suite (1-seg / 5-seg / add+remove / filter switch with Qt signal scope)
8. Workload peak memory by tier (isolated no-``tracemalloc`` RSS/VmHWM + ``tracemalloc`` peak)

Usage:
    QT_QPA_PLATFORM=offscreen python scripts/compare_perf_revisions.py --quick --json
    QT_QPA_PLATFORM=offscreen python scripts/compare_perf_revisions.py \\
        --before-ref bd239c7 --after-ref HEAD --sizes 500,1000,2000 --json
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import gc
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_PROFILE_ENV_VARS = ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
_BENCH_SIZES = (200, 500, 1000)


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _windows_memory_counters_mib() -> tuple[float | None, float | None]:
    """Query current and peak process WorkingSetSize on Windows via psapi/kernel32."""
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        handle = kernel32.GetCurrentProcess()
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        for dll_name, fn_name in (("psapi", "GetProcessMemoryInfo"), ("kernel32", "K32GetProcessMemoryInfo")):
            dll = getattr(ctypes.windll, dll_name, None)  # type: ignore[attr-defined]
            func = getattr(dll, fn_name, None) if dll is not None else None
            if func is None:
                continue
            func.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), ctypes.c_uint32]
            func.restype = ctypes.c_int
            if func(handle, ctypes.byref(counters), counters.cb):
                rss = round(counters.WorkingSetSize / (1024.0 * 1024.0), 2) if counters.WorkingSetSize > 0 else None
                peak = (
                    round(counters.PeakWorkingSetSize / (1024.0 * 1024.0), 2)
                    if counters.PeakWorkingSetSize > 0
                    else rss
                )
                return rss, peak
    except Exception:
        return None, None
    return None, None


def _memory_counters_mib() -> tuple[float | None, float | None]:
    """Return ``(current_rss_mib, peak_rss_mib)`` for the current process."""
    if sys.platform == "win32":
        return _windows_memory_counters_mib()
    rss_mib: float | None = None
    peak_mib: float | None = None
    status = Path("/proc/self/status")
    if status.is_file():
        for line in status.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and int(parts[1]) > 0:
                    rss_mib = round(int(parts[1]) / 1024.0, 2)
            elif line.startswith("VmHWM:"):
                parts = line.split()
                if len(parts) >= 2 and int(parts[1]) > 0:
                    peak_mib = round(int(parts[1]) / 1024.0, 2)
    if peak_mib is None or rss_mib is None:
        try:
            import resource

            usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            if usage > 0:
                divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
                max_rss = round(usage / divisor, 2)
                if peak_mib is None:
                    peak_mib = max_rss
                if rss_mib is None:
                    rss_mib = max_rss
        except Exception:
            pass
    return rss_mib, peak_mib


def _rss_mib() -> float | None:
    """Return current process resident set size in MiB, or None if unavailable."""
    return _memory_counters_mib()[0]


def _peak_rss_mib() -> float | None:
    """Return peak process resident set size (VmHWM / PeakWorkingSetSize) in MiB."""
    return _memory_counters_mib()[1]


@contextlib.contextmanager
def isolated_profile_env() -> Iterator[Path]:
    """Isolate APPDATA/XDG profile directories and keyring in a temporary directory."""
    saved_env = {key: os.environ.get(key) for key in _PROFILE_ENV_VARS}
    saved_keyring = None
    keyring_mod = None
    try:
        import keyring
        from keyring.backend import KeyringBackend

        class _MemoryKeyring(KeyringBackend):
            priority = 1

            def __init__(self) -> None:
                self._values: dict[tuple[str, str], str] = {}

            def get_password(self, service: str, username: str) -> str | None:
                return self._values.get((service, username))

            def set_password(self, service: str, username: str, password: str) -> None:
                self._values[(service, username)] = password

            def delete_password(self, service: str, username: str) -> None:
                self._values.pop((service, username), None)

        keyring_mod = keyring
        saved_keyring = keyring.get_keyring()
        keyring.set_keyring(_MemoryKeyring())
    except Exception:
        keyring_mod = None

    with tempfile.TemporaryDirectory(prefix="wuwaterm-bench-") as tmp_dir:
        for key in _PROFILE_ENV_VARS:
            os.environ[key] = tmp_dir
        try:
            yield Path(tmp_dir)
        finally:
            for key, old_val in saved_env.items():
                if old_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old_val
            if keyring_mod is not None and saved_keyring is not None:
                try:
                    keyring_mod.set_keyring(saved_keyring)
                except Exception:
                    pass


def _summarize(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    p95_idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    return {
        "min": round(ordered[0], 3),
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[p95_idx], 3),
        "max": round(ordered[-1], 3),
    }


def _summarize_optional(values: list[float | None]) -> dict[str, float] | None:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return _summarize(present)


def _cpu_wall_ratio(cpu_ms: float, wall_ms: float) -> float:
    return round(cpu_ms / wall_ms, 4) if wall_ms > 0.0 else 0.0


def _build_large_manuscript(segments: int) -> tuple[str, str]:
    """Build ``segments`` bilingual paragraphs sized (~485 src / ~1070 tgt chars) so
    ``pair_segments`` keeps a 1:1 pairing without merging or hard-cutting."""
    src_pad = "声骸共振记录校验。" * 50
    tgt_pad = " Echo resonance log check." * 38
    src_parts = [
        f"第{i + 1:04d}段：共鸣者漂泊者在今州城核对声骸共鸣频率与数值 {i + 10}。{src_pad}"
        for i in range(segments)
    ]
    tgt_parts = [
        f"Segment {i + 1:04d}: Rover verifies the Echo resonance frequency value {i + 10} in Jinzhou.{tgt_pad}"
        for i in range(segments)
    ]
    return "\n\n".join(src_parts), "\n\n".join(tgt_parts)


def _build_populated_long_payload(segments: int = 500, *, check_limits: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a v5-compatible long-mode payload with ``segments`` populated records and basis.

    Uses three distinct term surfaces mapped to ``verified_constraint``,
    ``confirmed_conflict``, and ``needs_review`` so ``sr.group_term_occurrences``
    produces non-empty groups for ``all``, ``confirmed``, ``pending``, and ``unhandled``.
    """
    from wuwaterm_client import manuscript, segment_records as sr
    from wuwaterm_client.segmentation import pair_segments

    source, target = _build_large_manuscript(segments)
    basis = {
        "rule_version": "review-v2",
        "dictionary": {
            "schema_version": "1",
            "source_commit": "a" * 40,
            "term_count": 1200,
            "revision": "b" * 64,
        },
        "matcher_revision": "c" * 64,
    }
    payload = manuscript.empty_workfile()
    payload.update(source=source, target=target, direction="en")
    pairs = pair_segments(source, target)
    parts = sr.normalize(payload, pairs, basis, check_limits=check_limits)
    payload = sr.with_parts(payload, parts)

    for idx in range(len(pairs)):
        req = sr.plan_request(payload, idx, basis)
        s_pos_res = req.source.index("共鸣者")
        t_pos_res = req.target.index("Rover")
        s_pos_echo = req.source.index("声骸")
        t_pos_echo = req.target.index("Echo")
        echo_verdict = "confirmed_conflict" if idx % 2 == 0 else "needs_review"
        report = {
            "request_id": f"bench-seg-{idx}",
            "rule_version": basis["rule_version"],
            "dictionary": basis["dictionary"],
            "matcher_revision": basis["matcher_revision"],
            "coverage": {
                "evaluated": 2,
                "not_evaluated": 0,
                "rules": list(sr.COVERAGE_RULES),
            },
            "truncated": False,
            "findings": [
                {
                    "rule_id": sr.TERM_PAIR_RULE,
                    "source_span": {"start": s_pos_res, "end": s_pos_res + len("共鸣者"), "text": "共鸣者"},
                    "target_span": {"start": t_pos_res, "end": t_pos_res + len("Rover"), "text": "Rover"},
                    "verdict": "verified_constraint",
                    "candidates": [
                        {
                            "candidate_id": f"{1:064x}",
                            "zh": "共鸣者",
                            "en": "Rover",
                            "category": "character",
                        }
                    ],
                    "candidates_truncated": False,
                },
                {
                    "rule_id": sr.TERM_PAIR_RULE,
                    "source_span": {"start": s_pos_echo, "end": s_pos_echo + len("声骸"), "text": "声骸"},
                    "target_span": {"start": t_pos_echo, "end": t_pos_echo + len("Echo"), "text": "Echo"},
                    "verdict": echo_verdict,
                    "candidates": [
                        {
                            "candidate_id": f"{2:064x}",
                            "zh": "声骸",
                            "en": "Echo",
                            "category": "system",
                        }
                    ],
                    "candidates_truncated": False,
                },
            ],
        }
        applied = sr.apply_response(payload, req, report, basis)
        if applied.outcome != "stored":
            raise RuntimeError(f"failed to store synthetic segment {idx}: {applied.outcome}")
        payload = sr.with_parts(payload, applied.parts)
    if segments > 0:
        completed = [i for i in range(0, len(pairs), 2)]
        payload["progress"] = {"current": len(pairs) // 2, "completed": completed}
    return payload, basis


def _build_large_recovery_payload(segments: int = 500) -> dict[str, Any]:
    """Build a valid serializable v5 workfile payload with ``segments`` (<= 512) populated records."""
    payload, _basis = _build_populated_long_payload(segments, check_limits=True)
    return payload


def _make_list_adapter(app_parent: Any = None):
    """Return a uniform adapter over ``ModelListView`` (after) or ``_WrappedListWidget`` (before)."""
    from dataclasses import fields
    from PySide6.QtCore import Qt

    try:
        from wuwaterm_client.ui import review_states
        from wuwaterm_client.ui.review_models import ModelListView, ReviewRow  # type: ignore[import-not-found]

        _row_fields = {f.name for f in fields(ReviewRow)}

        class _ModelListAdapter:
            backend_name = "ModelListView (QAbstractListModel + CachedRowDelegate)"
            supports_row_id = "row_id" in _row_fields

            def __init__(self) -> None:
                self.widget = ModelListView(app_parent)
                self.supports_incremental = hasattr(self.widget, "apply_rows")

            def _build_rows(self, specs: list[tuple[str, str, str, int]]) -> list[ReviewRow]:
                rows: list[ReviewRow] = []
                for text, state, tooltip, idx in specs:
                    kwargs: dict[str, Any] = {
                        "text": text,
                        "state": review_states.for_verdict(state),
                        "tooltip": tooltip,
                        "user_data": idx,
                        "filter_keys": frozenset({"all", state}),
                    }
                    if self.supports_row_id:
                        kwargs["row_id"] = idx
                    rows.append(ReviewRow(**kwargs))
                return rows

            def set_rows(self, specs: list[tuple[str, str, str, int]]) -> None:
                self.widget.set_rows(self._build_rows(specs))

            def apply_rows(self, specs: list[tuple[str, str, str, int]]) -> None:
                rows = self._build_rows(specs)
                if self.supports_incremental:
                    self.widget.apply_rows(rows)
                else:
                    self.widget.set_rows(rows)

            def apply_filter(self, key: str | None) -> None:
                self.widget.set_filter_key(key)

            def count(self) -> int:
                return self.widget.count()

            def jump_to(self, row: int) -> None:
                self.widget.setCurrentRow(row)
                self.widget.scrollToItem(self.widget.item(row))

        return _ModelListAdapter()
    except ImportError:
        from PySide6.QtWidgets import QListView, QListWidgetItem
        from wuwaterm_client.ui import review_states
        from wuwaterm_client.ui.manuscript_view import _WrappedListWidget  # type: ignore[attr-defined]

        class _LegacyListAdapter:
            backend_name = "_WrappedListWidget (QListWidget + _WordWrapDelegate)"
            supports_row_id = False
            supports_incremental = False

            def __init__(self) -> None:
                self.widget = _WrappedListWidget(app_parent)
                self.widget.setWordWrap(True)
                self.widget.setTextElideMode(Qt.TextElideMode.ElideNone)
                self.widget.setUniformItemSizes(False)
                self.widget.setResizeMode(QListView.ResizeMode.Adjust)
                self.widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                self._states: list[str] = []

            def set_rows(self, specs: list[tuple[str, str, str, int]]) -> None:
                self.widget.clear()
                self._states = []
                for text, state, tooltip, idx in specs:
                    item = QListWidgetItem(text)
                    item.setToolTip(tooltip)
                    item.setData(Qt.ItemDataRole.UserRole, idx)
                    review_states.mark(item, review_states.for_verdict(state))
                    self.widget.addItem(item)
                    self._states.append(state)

            def apply_rows(self, specs: list[tuple[str, str, str, int]]) -> None:
                self.set_rows(specs)

            def apply_filter(self, key: str | None) -> None:
                for i, state in enumerate(self._states):
                    hide = key not in (None, "all") and state != key
                    self.widget.setRowHidden(i, hide)

            def count(self) -> int:
                return self.widget.count()

            def jump_to(self, row: int) -> None:
                self.widget.setCurrentRow(row)
                self.widget.scrollToItem(self.widget.item(row))

        return _LegacyListAdapter()


def _cold_start_child_script(*, enable_tracemalloc: bool = False) -> str:
    """Self-contained snippet executed inside a fresh subprocess for Cold Start + Idle RSS.

    When ``enable_tracemalloc`` is False (the default for cold start & RSS),
    ``tracemalloc`` is not imported or started so its allocation hooks and
    bookkeeping memory never skew startup latency or ``VmRSS``.
    """
    tm_setup = "import tracemalloc\ntracemalloc.start()\n" if enable_tracemalloc else ""
    tm_collect = (
        "cur_bytes, peak_bytes = tracemalloc.get_traced_memory()\n"
        "tracemalloc.stop()\n"
        if enable_tracemalloc
        else "cur_bytes, peak_bytes = 0, 0\n"
    )
    return f"""
import ctypes, gc, json, os, sys, time
from pathlib import Path

t_start = time.perf_counter()
c_start = time.process_time()
{tm_setup}
import qasync
from PySide6.QtWidgets import QApplication
from wuwaterm_client import i18n, strings, theme
from wuwaterm_client.config import ClientConfig
from wuwaterm_client.ui.main_window import MainWindow

def _memory_mib():
    if sys.platform == "win32":
        try:
            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_uint32),
                    ("PageFaultCount", ctypes.c_uint32),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.argtypes = []
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            h = k32.GetCurrentProcess()
            c = _PMC()
            c.cb = ctypes.sizeof(c)
            for dll_name, fn_name in (("psapi", "GetProcessMemoryInfo"), ("kernel32", "K32GetProcessMemoryInfo")):
                dll = getattr(ctypes.windll, dll_name, None)
                fn = getattr(dll, fn_name, None) if dll is not None else None
                if fn is None:
                    continue
                fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PMC), ctypes.c_uint32]
                fn.restype = ctypes.c_int
                if fn(h, ctypes.byref(c), c.cb):
                    rss = round(c.WorkingSetSize / (1024.0 * 1024.0), 2) if c.WorkingSetSize > 0 else None
                    peak = round(c.PeakWorkingSetSize / (1024.0 * 1024.0), 2) if c.PeakWorkingSetSize > 0 else rss
                    return rss, peak
        except Exception:
            return None, None
        return None, None
    rss_val = peak_val = None
    status = Path("/proc/self/status")
    if status.is_file():
        for line in status.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and int(parts[1]) > 0:
                    rss_val = round(int(parts[1]) / 1024.0, 2)
            elif line.startswith("VmHWM:"):
                parts = line.split()
                if len(parts) >= 2 and int(parts[1]) > 0:
                    peak_val = round(int(parts[1]) / 1024.0, 2)
    return rss_val, peak_val

try:
    import keyring
    from keyring.backend import KeyringBackend

    class _MemoryKeyring(KeyringBackend):
        priority = 1

        def __init__(self) -> None:
            self._values: dict[tuple[str, str], str] = {{}}

        def get_password(self, service: str, username: str) -> str | None:
            return self._values.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self._values[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            self._values.pop((service, username), None)

    keyring.set_keyring(_MemoryKeyring())
except Exception:
    pass

app = QApplication([])
app.setApplicationName(strings.APP_TITLE)
app.setStyle("Fusion")
i18n.install_qt_translations(app)
theme.apply_theme(app, theme.SCHEME_LIGHT)
loop = qasync.QEventLoop(app)

t_win = time.perf_counter()
window = MainWindow(config=ClientConfig())
window.resize(1440, 900)
window.show()
app.processEvents()
t_ready = time.perf_counter()
c_ready = time.process_time()

gc.collect()
app.processEvents()
rss_mib, peak_rss_mib = _memory_mib()
{tm_collect}
window.manuscript_view.confirm_discard = lambda: True
window.close()
window.deleteLater()
app.processEvents()
loop.close()

wall_ms = (t_ready - t_start) * 1000.0
cpu_ms = (c_ready - c_start) * 1000.0
print(json.dumps({{
    "cold_start_ms": wall_ms,
    "cold_start_cpu_ms": cpu_ms,
    "cold_start_cpu_wall_ratio": round(cpu_ms / wall_ms, 4) if wall_ms > 0 else 0.0,
    "window_construct_ms": (t_ready - t_win) * 1000.0,
    "idle_rss_mib": rss_mib,
    "idle_peak_rss_mib": peak_rss_mib,
    "idle_tracemalloc_current_mib": round(cur_bytes / (1024.0 * 1024.0), 2) if {enable_tracemalloc!r} else None,
    "idle_tracemalloc_peak_mib": round(peak_bytes / (1024.0 * 1024.0), 2) if {enable_tracemalloc!r} else None,
}}))
"""


def _run_cold_subprocess(repo_root: Path, *, enable_tracemalloc: bool) -> tuple[dict[str, Any], float]:
    snippet = _cold_start_child_script(enable_tracemalloc=enable_tracemalloc)
    src_dir = str((repo_root / "src").resolve())
    with tempfile.TemporaryDirectory(prefix="wuwaterm-cold-") as tmp_dir:
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
        for key in _PROFILE_ENV_VARS:
            env[key] = tmp_dir
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=True,
        )
        elapsed_wall = (time.perf_counter() - t0) * 1000.0
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1]), elapsed_wall


def measure_cold_start_and_idle_rss(repo_root: Path, samples: int) -> dict[str, Any]:
    """Spawn ``samples`` clean subprocesses without ``tracemalloc`` for cold start and idle RSS,
    plus a separate ``tracemalloc`` probe subprocess."""
    cold_ms: list[float] = []
    cold_cpu_ms: list[float] = []
    cold_cpu_ratio: list[float] = []
    win_ms: list[float] = []
    wall_ms: list[float] = []
    rss_vals: list[float | None] = []
    peak_rss_vals: list[float | None] = []

    for _ in range(samples):
        payload, elapsed_wall = _run_cold_subprocess(repo_root, enable_tracemalloc=False)
        cold_ms.append(float(payload["cold_start_ms"]))
        cold_cpu_ms.append(float(payload["cold_start_cpu_ms"]))
        cold_cpu_ratio.append(float(payload["cold_start_cpu_wall_ratio"]))
        win_ms.append(float(payload["window_construct_ms"]))
        wall_ms.append(elapsed_wall)
        rss_vals.append(payload.get("idle_rss_mib"))
        peak_rss_vals.append(payload.get("idle_peak_rss_mib"))

    tm_payload, _ = _run_cold_subprocess(repo_root, enable_tracemalloc=True)
    tm_cur_vals = [float(tm_payload["idle_tracemalloc_current_mib"])]
    tm_peak_vals = [float(tm_payload["idle_tracemalloc_peak_mib"])]

    return {
        "samples": samples,
        "cold_start_ms": _summarize(cold_ms),
        "cold_start_cpu_ms": _summarize(cold_cpu_ms),
        "cold_start_cpu_wall_ratio": _summarize(cold_cpu_ratio),
        "window_construct_ms": _summarize(win_ms),
        "subprocess_wall_ms": _summarize(wall_ms),
        "idle_rss_mib": _summarize_optional(rss_vals),
        "idle_peak_rss_mib": _summarize_optional(peak_rss_vals),
        "idle_tracemalloc_current_mib": _summarize(tm_cur_vals),
        "idle_tracemalloc_peak_mib": _summarize(tm_peak_vals),
    }


def measure_typing_latency(app: Any, keystrokes: int, *, segments: int = 500) -> dict[str, Any]:
    """Measure ``segments``-segment keystroke dispatch + debounced state-sync latency inside MainWindow."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from wuwaterm_client.config import ClientConfig
    from wuwaterm_client.manuscript import empty_workfile
    from wuwaterm_client.ui.main_window import MainWindow
    from wuwaterm_client.ui.manuscript_view import TRACK_SEGMENTS

    source, target = _build_large_manuscript(segments)
    window = MainWindow(config=ClientConfig())
    window.resize(1440, 900)
    window.show()
    view = window.manuscript_view
    payload = empty_workfile()
    payload.update(source=source, target=target, direction="en")
    view._set_payload(payload)
    view._show_track(TRACK_SEGMENTS)
    view._refresh_derived()
    view.target_edit.setFocus()
    view.target_edit.set_raw_cursor_offset(len(target) // 2)
    app.processEvents()

    dispatch_ms: list[float] = []
    sync_ms: list[float] = []
    combined_ms: list[float] = []
    combined_cpu_ms: list[float] = []
    cpu_ratios: list[float] = []
    try:
        for _ in range(keystrokes):
            t0 = time.perf_counter()
            c0 = time.process_time()
            QTest.keyClick(view.target_edit, Qt.Key.Key_A)
            app.processEvents()
            t1 = time.perf_counter()
            view._derived_timer.stop()
            view._caret_timer.stop()
            view._refresh_derived()
            view._follow_caret()
            app.processEvents()
            t2 = time.perf_counter()
            c2 = time.process_time()

            wall = (t2 - t0) * 1000.0
            cpu = (c2 - c0) * 1000.0
            dispatch_ms.append((t1 - t0) * 1000.0)
            sync_ms.append((t2 - t1) * 1000.0)
            combined_ms.append(wall)
            combined_cpu_ms.append(cpu)
            cpu_ratios.append(_cpu_wall_ratio(cpu, wall))
    finally:
        view._recovery_timer.stop()
        view._derived_timer.stop()
        view._caret_timer.stop()
        view.confirm_discard = lambda: True
        window.close()
        window.deleteLater()
        app.processEvents()

    return {
        "segments": segments,
        "source_chars": len(source),
        "target_chars": len(target),
        "keystrokes": keystrokes,
        "keystroke_dispatch_ms": _summarize(dispatch_ms),
        "state_sync_ms": _summarize(sync_ms),
        "combined_ms": _summarize(combined_ms),
        "combined_cpu_ms": _summarize(combined_cpu_ms),
        "cpu_wall_ratio": _summarize(cpu_ratios),
    }


def measure_large_manuscript_refresh(
    app: Any,
    samples: int,
    sizes: tuple[int, ...] = _BENCH_SIZES,
    *,
    populated_cache: dict[int, tuple[dict[str, Any], dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Measure manuscript load & filter refresh on ManuscriptView and list widget."""
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.manuscript import empty_workfile
    from wuwaterm_client.ui.manuscript_view import TRACK_SEGMENTS, TRACK_TERMS, ManuscriptView

    by_size: dict[str, Any] = {}
    adapter_name = ""

    for seg_count in sizes:
        source, target = _build_large_manuscript(seg_count)
        if populated_cache is not None and seg_count in populated_cache:
            populated_payload, basis = populated_cache[seg_count]
        else:
            populated_payload, basis = _build_populated_long_payload(seg_count, check_limits=False)
            if populated_cache is not None:
                populated_cache[seg_count] = (populated_payload, basis)
        row_specs = [
            (
                f"共鸣者术语 #{i + 1}\nResonator Term #{i + 1} · 第 {(i % seg_count) + 1} 段",
                ("verified_constraint", "confirmed_conflict", "needs_review", "not_evaluated")[i % 4],
                f"Tooltip detail for item {i + 1}",
                i,
            )
            for i in range(seg_count)
        ]

        seg_load_ms: list[float] = []
        seg_load_cpu_ms: list[float] = []
        seg_load_cpu_ratio: list[float] = []
        term_load_ms: list[float] = []
        term_load_cpu_ms: list[float] = []
        term_load_cpu_ratio: list[float] = []
        view_filter_ms: list[float] = []
        view_filter_cpu_ms: list[float] = []
        view_filter_cpu_ratio: list[float] = []
        widget_load_ms: list[float] = []
        widget_filter_ms: list[float] = []
        term_group_count = 0

        for _ in range(samples):
            view = ManuscriptView(ApiClient(None))
            view.resize(1280, 760)
            view.show()
            app.processEvents()
            try:
                plain_payload = empty_workfile()
                plain_payload.update(source=source, target=target, direction="en")

                t0 = time.perf_counter()
                c0 = time.process_time()
                view._set_payload(plain_payload)
                view._show_track(TRACK_SEGMENTS)
                view._refresh_derived()
                app.processEvents()
                seg_wall = (time.perf_counter() - t0) * 1000.0
                seg_cpu = (time.process_time() - c0) * 1000.0
                seg_load_ms.append(seg_wall)
                seg_load_cpu_ms.append(seg_cpu)
                seg_load_cpu_ratio.append(_cpu_wall_ratio(seg_cpu, seg_wall))

                view._controller.capabilities = frozenset()
                view._term_basis = basis
                view._set_payload(populated_payload)
                view._records()
                app.processEvents()

                t1 = time.perf_counter()
                c1 = time.process_time()
                view._show_track(TRACK_TERMS)
                view._show_segment_term_report()
                app.processEvents()
                term_wall = (time.perf_counter() - t1) * 1000.0
                term_cpu = (time.process_time() - c1) * 1000.0
                if len(view._term_groups_data) == 0 or view.term_groups.count() == 0 or view.findings.count() == 0:
                    raise RuntimeError(
                        f"expected non-empty term_groups and findings for {seg_count} segments, "
                        f"got groups={len(view._term_groups_data)} rows={view.term_groups.count()} "
                        f"findings={view.findings.count()}"
                    )
                term_load_ms.append(term_wall)
                term_load_cpu_ms.append(term_cpu)
                term_load_cpu_ratio.append(_cpu_wall_ratio(term_cpu, term_wall))
                term_group_count = len(view._term_groups_data)

                t2 = time.perf_counter()
                c2 = time.process_time()
                for target_key in ("all", "confirmed", "pending", "unhandled"):
                    idx = view.term_filter_combo.findData(target_key)
                    if idx < 0:
                        raise RuntimeError(f"missing term_filter_combo option {target_key!r}")
                    view.term_filter_combo.setCurrentIndex(idx)
                    app.processEvents()
                    if view.term_groups.count() == 0:
                        raise RuntimeError(f"term_groups became empty under filter {target_key!r}")
                flt_wall = (time.perf_counter() - t2) * 1000.0
                flt_cpu = (time.process_time() - c2) * 1000.0
                view_filter_ms.append(flt_wall)
                view_filter_cpu_ms.append(flt_cpu)
                view_filter_cpu_ratio.append(_cpu_wall_ratio(flt_cpu, flt_wall))
            finally:
                view._derived_timer.stop()
                view._caret_timer.stop()
                view._recovery_timer.stop()
                view.close()
                view.deleteLater()
                app.processEvents()

            adapter = _make_list_adapter()
            adapter_name = adapter.backend_name
            adapter.widget.resize(320, 480)
            adapter.widget.show()
            app.processEvents()
            try:
                tw0 = time.perf_counter()
                adapter.set_rows(row_specs)
                app.processEvents()
                widget_load_ms.append((time.perf_counter() - tw0) * 1000.0)

                tw1 = time.perf_counter()
                for fkey in ("needs_review", "confirmed_conflict", "all"):
                    adapter.apply_filter(fkey)
                    app.processEvents()
                widget_filter_ms.append((time.perf_counter() - tw1) * 1000.0)
            finally:
                adapter.widget.close()
                adapter.widget.deleteLater()
                app.processEvents()

        by_size[str(seg_count)] = {
            "segments": seg_count,
            "source_chars": len(source),
            "target_chars": len(target),
            "term_group_count": term_group_count,
            "segment_list_load_ms": _summarize(seg_load_ms),
            "segment_list_load_cpu_ms": _summarize(seg_load_cpu_ms),
            "segment_list_load_cpu_wall_ratio": _summarize(seg_load_cpu_ratio),
            "term_report_load_ms": _summarize(term_load_ms),
            "term_report_load_cpu_ms": _summarize(term_load_cpu_ms),
            "term_report_load_cpu_wall_ratio": _summarize(term_load_cpu_ratio),
            "view_filter_cycle_ms": _summarize(view_filter_ms),
            "view_filter_cycle_cpu_ms": _summarize(view_filter_cpu_ms),
            "view_filter_cycle_cpu_wall_ratio": _summarize(view_filter_cpu_ratio),
            "widget_bulk_load_ms": _summarize(widget_load_ms),
            "widget_filter_cycle_ms": _summarize(widget_filter_ms),
        }

    return {
        "samples": samples,
        "list_backend": adapter_name,
        "sizes": by_size,
    }


def measure_scroll_perf(app: Any, item_count: int, samples: int, scroll_steps: int) -> dict[str, Any]:
    """Measure viewport scroll traversal, delegate paint/render, 5-jump scroll, and resize relayout."""
    from PySide6.QtGui import QPixmap

    adapter = _make_list_adapter()
    widget = adapter.widget
    widget.resize(320, 480)
    widget.show()
    app.processEvents()

    states = ("verified_constraint", "confirmed_conflict", "needs_review", "not_evaluated")
    mod_base = max(1, item_count)
    row_specs = [
        (
            f"共鸣者术语 #{i + 1}：声骸共鸣校准词条\nResonator Term #{i + 1} · Segment {(i % mod_base) + 1} verification context",
            states[i % len(states)],
            f"Tooltip detail for item {i + 1}",
            i,
        )
        for i in range(item_count)
    ]

    viewport_scroll_ms: list[float] = []
    jump5_ms: list[float] = []
    resize_relayout_ms: list[float] = []
    total_wall_ms: list[float] = []
    total_cpu_ms: list[float] = []
    cpu_ratios: list[float] = []
    try:
        adapter.set_rows(row_specs)
        app.processEvents()
        sb = widget.verticalScrollBar()
        vp_size = widget.viewport().size()
        canvas = QPixmap(max(1, vp_size.width()), max(1, vp_size.height()))

        for _ in range(samples):
            sb.setValue(sb.minimum())
            app.processEvents()

            c_start = time.process_time()
            t0 = time.perf_counter()
            sb_min = sb.minimum()
            sb_max = max(sb_min, sb.maximum())
            steps = max(2, scroll_steps)
            for s in range(steps):
                pos = sb_min + ((sb_max - sb_min) * s) // (steps - 1)
                sb.setValue(pos)
                app.processEvents()
                widget.viewport().render(canvas)
            viewport_scroll_ms.append((time.perf_counter() - t0) * 1000.0)

            t1 = time.perf_counter()
            for target_row in (0, item_count // 4, item_count // 2, (item_count * 3) // 4, item_count - 1):
                adapter.jump_to(target_row)
            app.processEvents()
            widget.viewport().render(canvas)
            jump5_ms.append((time.perf_counter() - t1) * 1000.0)

            t2 = time.perf_counter()
            widget.resize(380, 480)
            app.processEvents()
            widget.viewport().render(QPixmap(max(1, widget.viewport().width()), max(1, widget.viewport().height())))
            widget.resize(320, 480)
            app.processEvents()
            widget.viewport().render(canvas)
            t_end = time.perf_counter()
            c_end = time.process_time()
            resize_relayout_ms.append((t_end - t2) * 1000.0)

            wall = (t_end - t0) * 1000.0
            cpu = (c_end - c_start) * 1000.0
            total_wall_ms.append(wall)
            total_cpu_ms.append(cpu)
            cpu_ratios.append(_cpu_wall_ratio(cpu, wall))
    finally:
        widget.close()
        widget.deleteLater()
        app.processEvents()

    return {
        "item_count": item_count,
        "scroll_steps": scroll_steps,
        "list_backend": adapter.backend_name,
        "viewport_scroll_render_ms": _summarize(viewport_scroll_ms),
        "scroll_5_jumps_ms": _summarize(jump5_ms),
        "resize_relayout_render_ms": _summarize(resize_relayout_ms),
        "total_wall_ms": _summarize(total_wall_ms),
        "total_cpu_ms": _summarize(total_cpu_ms),
        "cpu_wall_ratio": _summarize(cpu_ratios),
    }


def measure_draft_recovery(app: Any, tmp_dir: Path, samples: int, segments: int = 500) -> dict[str, Any]:
    """Measure deserializing and restoring a large 500-segment v5 recovery draft into ManuscriptView."""
    from wuwaterm_client import recovery
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    draft_path = tmp_dir / "recovery" / "draft.json"
    payload = _build_large_recovery_payload(segments)
    recovery.save_recovery(draft_path, payload, source_path=str(tmp_dir / "source-manuscript.json"))
    draft_bytes = draft_path.stat().st_size

    deserialize_ms: list[float] = []
    restore_workbench_ms: list[float] = []
    total_ms: list[float] = []

    for _ in range(samples):
        view = ManuscriptView(ApiClient(None), recovery_path=draft_path)
        view.resize(1280, 760)
        view.show()
        app.processEvents()
        try:
            t0 = time.perf_counter()
            state = recovery.load_recovery(draft_path)
            t1 = time.perf_counter()
            if state.status != "valid" or state.payload is None:
                raise RuntimeError(f"unexpected recovery state: {state.status} ({state.error})")
            view._restore_recovery_draft(state)
            app.processEvents()
            t2 = time.perf_counter()

            deserialize_ms.append((t1 - t0) * 1000.0)
            restore_workbench_ms.append((t2 - t1) * 1000.0)
            total_ms.append((t2 - t0) * 1000.0)
        finally:
            view._recovery_timer.stop()
            view._derived_timer.stop()
            view._caret_timer.stop()
            view.close()
            view.deleteLater()
            app.processEvents()

    return {
        "segments": segments,
        "draft_kib": round(draft_bytes / 1024.0, 2),
        "samples": samples,
        "deserialize_ms": _summarize(deserialize_ms),
        "restore_workbench_ms": _summarize(restore_workbench_ms),
        "total_ms": _summarize(total_ms),
    }


class _ModelSignalSpy:
    """Count Qt model mutation signals (``modelReset``, ``rowsInserted``, ``rowsRemoved``, ``dataChanged``)."""

    def __init__(self, widget: Any) -> None:
        self._connections: list[tuple[Any, Any]] = []
        self._targets: dict[str, Any] = {}
        self._counts: dict[str, dict[str, int]] = {}
        if hasattr(widget, "source_model") and hasattr(widget, "proxy_model"):
            self._attach("source", widget.source_model)
            self._attach("proxy", widget.proxy_model)
        elif hasattr(widget, "model") and widget.model() is not None:
            self._attach("source", widget.model())

    @staticmethod
    def _empty_counts() -> dict[str, int]:
        return {
            "model_reset_count": 0,
            "layout_changed_events": 0,
            "rows_inserted_events": 0,
            "rows_inserted_rows": 0,
            "rows_removed_events": 0,
            "rows_removed_rows": 0,
            "data_changed_events": 0,
            "data_changed_rows": 0,
        }

    def _attach(self, name: str, model: Any) -> None:
        self._targets[name] = model
        self._counts[name] = self._empty_counts()
        counts = self._counts[name]

        def on_reset() -> None:
            counts["model_reset_count"] += 1

        def on_layout_changed(*_args: Any) -> None:
            counts["layout_changed_events"] += 1

        def on_inserted(_parent: Any, first: int, last: int) -> None:
            counts["rows_inserted_events"] += 1
            counts["rows_inserted_rows"] += max(0, last - first + 1)

        def on_removed(_parent: Any, first: int, last: int) -> None:
            counts["rows_removed_events"] += 1
            counts["rows_removed_rows"] += max(0, last - first + 1)

        def on_data_changed(top_left: Any, bottom_right: Any, *_args: Any) -> None:
            counts["data_changed_events"] += 1
            if top_left.isValid() and bottom_right.isValid():
                counts["data_changed_rows"] += max(0, bottom_right.row() - top_left.row() + 1)

        for sig, slot in (
            (model.modelReset, on_reset),
            (model.layoutChanged, on_layout_changed),
            (model.rowsInserted, on_inserted),
            (model.rowsRemoved, on_removed),
            (model.dataChanged, on_data_changed),
        ):
            sig.connect(slot)
            self._connections.append((sig, slot))

    def reset(self) -> None:
        for counts in self._counts.values():
            for key in counts:
                counts[key] = 0

    def snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, model in self._targets.items():
            c = dict(self._counts[name])
            total_rows = int(model.rowCount())
            touched = (
                total_rows
                if c["model_reset_count"] > 0
                else c["rows_inserted_rows"] + c["rows_removed_rows"] + c["data_changed_rows"]
            )
            out[name] = {
                **c,
                "total_rows": total_rows,
                "touched_rows": touched,
                "touched_ratio": round(touched / total_rows, 6) if total_rows > 0 else 0.0,
                "reset_avoided": c["model_reset_count"] == 0,
            }
        return out

    def close(self) -> None:
        for sig, slot in self._connections:
            try:
                sig.disconnect(slot)
            except Exception:
                pass
        self._connections.clear()


def _distinct_sample_indices(seg_count: int, desired: int) -> list[int]:
    if seg_count <= 0:
        return []
    anchors = [0, seg_count // 4, seg_count // 2, (seg_count * 3) // 4, seg_count - 1]
    seen: list[int] = []
    for idx in anchors:
        if 0 <= idx < seg_count and idx not in seen:
            seen.append(idx)
    for idx in range(seg_count):
        if len(seen) >= min(desired, seg_count):
            break
        if idx not in seen:
            seen.append(idx)
    return seen[: min(desired, seg_count)]


def _build_mutated_parts(
    base_payload: dict[str, Any],
    basis: dict[str, Any],
    *,
    modify_indices: tuple[int, ...] = (),
    add_indices: tuple[int, ...] = (),
    remove_echo_indices: tuple[int, ...] = (),
):
    """Build deterministic modified ``Parts`` for incremental update benchmarks."""
    from wuwaterm_client import segment_records as sr

    payload = dict(base_payload)
    target_indices = sorted(set(modify_indices) | set(add_indices) | set(remove_echo_indices))
    segments_copy = [dict(seg) for seg in payload.get("segments") or ()]
    for idx in target_indices:
        if 0 <= idx < len(segments_copy):
            segments_copy[idx]["status"] = "stale"
    payload["segments"] = segments_copy
    for idx in target_indices:
        req = sr.plan_request(payload, idx, basis)
        s_pos_res = req.source.index("共鸣者")
        t_pos_res = req.target.index("Rover")
        findings: list[dict[str, Any]] = [
            {
                "rule_id": sr.TERM_PAIR_RULE,
                "source_span": {"start": s_pos_res, "end": s_pos_res + len("共鸣者"), "text": "共鸣者"},
                "target_span": {"start": t_pos_res, "end": t_pos_res + len("Rover"), "text": "Rover"},
                "verdict": "verified_constraint",
                "candidates": [
                    {
                        "candidate_id": f"{1:064x}",
                        "zh": "共鸣者",
                        "en": "Rover",
                        "category": "character",
                    }
                ],
                "candidates_truncated": False,
            }
        ]
        if idx not in remove_echo_indices:
            s_pos_echo = req.source.index("声骸")
            t_pos_echo = req.target.index("Echo")
            echo_verdict = (
                "verified_constraint"
                if idx in modify_indices
                else ("confirmed_conflict" if idx % 2 == 0 else "needs_review")
            )
            findings.append(
                {
                    "rule_id": sr.TERM_PAIR_RULE,
                    "source_span": {"start": s_pos_echo, "end": s_pos_echo + len("声骸"), "text": "声骸"},
                    "target_span": {"start": t_pos_echo, "end": t_pos_echo + len("Echo"), "text": "Echo"},
                    "verdict": echo_verdict,
                    "candidates": [
                        {
                            "candidate_id": f"{2:064x}",
                            "zh": "声骸",
                            "en": "Echo",
                            "category": "system",
                        }
                    ],
                    "candidates_truncated": False,
                }
            )
        if idx in add_indices:
            s_pos_city = req.source.index("今州城")
            t_pos_city = req.target.index("Jinzhou")
            findings.append(
                {
                    "rule_id": sr.TERM_PAIR_RULE,
                    "source_span": {"start": s_pos_city, "end": s_pos_city + len("今州城"), "text": "今州城"},
                    "target_span": {"start": t_pos_city, "end": t_pos_city + len("Jinzhou"), "text": "Jinzhou"},
                    "verdict": "needs_review",
                    "candidates": [
                        {
                            "candidate_id": f"{3:064x}",
                            "zh": "今州城",
                            "en": "Jinzhou",
                            "category": "place",
                        }
                    ],
                    "candidates_truncated": False,
                }
            )
        report = {
            "request_id": f"bench-seg-mut-{idx}",
            "rule_version": basis["rule_version"],
            "dictionary": basis["dictionary"],
            "matcher_revision": basis["matcher_revision"],
            "coverage": {
                "evaluated": len(findings),
                "not_evaluated": 0,
                "rules": list(sr.COVERAGE_RULES),
            },
            "truncated": False,
            "findings": findings,
        }
        applied = sr.apply_response(payload, req, report, basis)
        if applied.outcome != "stored":
            raise RuntimeError(f"failed to store mutated segment {idx}: {applied.outcome}")
        payload = sr.with_parts(payload, applied.parts)
    return sr.parts_of(payload)


def _measure_view_incremental_case(
    app: Any,
    view: Any,
    base_parts: Any,
    mutated_parts: Any,
    samples: int,
    findings_spy: _ModelSignalSpy,
    groups_spy: _ModelSignalSpy,
) -> dict[str, Any]:
    wall_ms: list[float] = []
    cpu_ms: list[float] = []
    ratios: list[float] = []
    last_findings_scope: dict[str, Any] = {}
    last_groups_scope: dict[str, Any] = {}

    for _ in range(samples):
        findings_spy.reset()
        groups_spy.reset()
        t0 = time.perf_counter()
        c0 = time.process_time()
        view._put_parts(mutated_parts)
        view._show_segment_term_report()
        app.processEvents()
        wall = (time.perf_counter() - t0) * 1000.0
        cpu = (time.process_time() - c0) * 1000.0
        wall_ms.append(wall)
        cpu_ms.append(cpu)
        ratios.append(_cpu_wall_ratio(cpu, wall))
        last_findings_scope = findings_spy.snapshot()
        last_groups_scope = groups_spy.snapshot()

        view._put_parts(base_parts)
        view._show_segment_term_report()
        app.processEvents()

    return {
        "wall_ms": _summarize(wall_ms),
        "cpu_ms": _summarize(cpu_ms),
        "cpu_wall_ratio": _summarize(ratios),
        "supports_incremental": hasattr(view.findings, "apply_rows"),
        "findings_scope": last_findings_scope,
        "term_groups_scope": last_groups_scope,
    }


def measure_incremental_updates(
    app: Any,
    samples: int,
    sizes: tuple[int, ...] = _BENCH_SIZES,
    *,
    populated_cache: dict[int, tuple[dict[str, Any], dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Measure D2 incremental update latency, CPU, and Qt signal scope (with bd239c7 fallback)."""
    from wuwaterm_client import segment_records as sr
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import TRACK_TERMS, ManuscriptView

    by_size: dict[str, Any] = {}
    for seg_count in sizes:
        if populated_cache is not None and seg_count in populated_cache:
            base_payload, basis = populated_cache[seg_count]
        else:
            base_payload, basis = _build_populated_long_payload(seg_count, check_limits=False)
            if populated_cache is not None:
                populated_cache[seg_count] = (base_payload, basis)

        base_parts = sr.parts_of(base_payload)
        one_idx = (seg_count // 2,)
        five_indices = tuple(_distinct_sample_indices(seg_count, 5))
        add_indices = five_indices[:3]
        remove_indices = five_indices[3:]

        parts_1 = _build_mutated_parts(base_payload, basis, modify_indices=one_idx)
        parts_5 = _build_mutated_parts(base_payload, basis, modify_indices=five_indices)
        parts_add_remove_5 = _build_mutated_parts(
            base_payload,
            basis,
            add_indices=add_indices,
            remove_echo_indices=remove_indices,
        )

        view = ManuscriptView(ApiClient(None))
        view.resize(1280, 760)
        view.show()
        app.processEvents()
        findings_spy = _ModelSignalSpy(view.findings)
        groups_spy = _ModelSignalSpy(view.term_groups)
        try:
            view._controller.capabilities = frozenset()
            view._term_basis = basis
            view._set_payload(base_payload)
            view._records()
            view._show_track(TRACK_TERMS)
            all_idx = view.term_filter_combo.findData("all")
            if all_idx >= 0:
                view.term_filter_combo.setCurrentIndex(all_idx)
            view._show_segment_term_report()
            app.processEvents()

            view_1_seg = _measure_view_incremental_case(
                app, view, base_parts, parts_1, samples, findings_spy, groups_spy
            )
            view_5_seg = _measure_view_incremental_case(
                app, view, base_parts, parts_5, samples, findings_spy, groups_spy
            )
            view_add_remove_5 = _measure_view_incremental_case(
                app, view, base_parts, parts_add_remove_5, samples, findings_spy, groups_spy
            )

            flt_wall_ms: list[float] = []
            flt_cpu_ms: list[float] = []
            flt_ratios: list[float] = []
            last_flt_findings: dict[str, Any] = {}
            last_flt_groups: dict[str, Any] = {}
            for _ in range(samples):
                findings_spy.reset()
                groups_spy.reset()
                t0 = time.perf_counter()
                c0 = time.process_time()
                for target_key in ("confirmed", "pending", "unhandled", "all"):
                    idx = view.term_filter_combo.findData(target_key)
                    if idx >= 0:
                        view.term_filter_combo.setCurrentIndex(idx)
                        app.processEvents()
                wall = (time.perf_counter() - t0) * 1000.0
                cpu = (time.process_time() - c0) * 1000.0
                flt_wall_ms.append(wall)
                flt_cpu_ms.append(cpu)
                flt_ratios.append(_cpu_wall_ratio(cpu, wall))
                last_flt_findings = findings_spy.snapshot()
                last_flt_groups = groups_spy.snapshot()

            view_filter_switch = {
                "wall_ms": _summarize(flt_wall_ms),
                "cpu_ms": _summarize(flt_cpu_ms),
                "cpu_wall_ratio": _summarize(flt_ratios),
                "supports_incremental": hasattr(view.findings, "apply_rows"),
                "findings_scope": last_flt_findings,
                "term_groups_scope": last_flt_groups,
            }
        finally:
            findings_spy.close()
            groups_spy.close()
            view._derived_timer.stop()
            view._caret_timer.stop()
            view._recovery_timer.stop()
            view.close()
            view.deleteLater()
            app.processEvents()

        row_count = seg_count * 2
        base_specs = [
            (
                f"共鸣者术语 #{i + 1}\nResonator Term #{i + 1} · 第 {(i % seg_count) + 1} 段",
                ("verified_constraint", "confirmed_conflict", "needs_review", "not_evaluated")[i % 4],
                f"Tooltip detail for item {i + 1}",
                i,
            )
            for i in range(row_count)
        ]
        mod_1_specs = list(base_specs)
        mid = row_count // 2
        mod_1_specs[mid] = (
            mod_1_specs[mid][0] + " [已复核]",
            "verified_constraint",
            mod_1_specs[mid][2],
            mid,
        )

        edit_5_specs = list(base_specs)
        rm_pos = min(len(edit_5_specs) - 1, max(0, row_count // 5))
        del edit_5_specs[rm_pos]
        for pos in (row_count // 4, (row_count * 3) // 4):
            if 0 <= pos < len(edit_5_specs):
                orig = edit_5_specs[pos]
                edit_5_specs[pos] = (orig[0] + " [已复核]", "verified_constraint", orig[2], orig[3])
        ins_pos_1 = min(len(edit_5_specs), row_count // 3)
        edit_5_specs.insert(ins_pos_1, ("新增术语 A\nNew Term A", "needs_review", "Added A", row_count))
        ins_pos_2 = min(len(edit_5_specs), (row_count * 2) // 3)
        edit_5_specs.insert(ins_pos_2, ("新增术语 B\nNew Term B", "confirmed_conflict", "Added B", row_count + 1))

        adapter = _make_list_adapter()
        adapter.widget.resize(320, 480)
        adapter.widget.show()
        app.processEvents()
        widget_spy = _ModelSignalSpy(adapter.widget)
        try:
            adapter.set_rows(base_specs)
            app.processEvents()

            def _run_widget_case(specs: list[tuple[str, str, str, int]]) -> dict[str, Any]:
                w_ms: list[float] = []
                c_ms: list[float] = []
                r_vals: list[float] = []
                scope: dict[str, Any] = {}
                for _ in range(samples):
                    widget_spy.reset()
                    t0 = time.perf_counter()
                    c0 = time.process_time()
                    adapter.apply_rows(specs)
                    app.processEvents()
                    wall = (time.perf_counter() - t0) * 1000.0
                    cpu = (time.process_time() - c0) * 1000.0
                    w_ms.append(wall)
                    c_ms.append(cpu)
                    r_vals.append(_cpu_wall_ratio(cpu, wall))
                    scope = widget_spy.snapshot()

                    adapter.set_rows(base_specs)
                    app.processEvents()
                return {
                    "wall_ms": _summarize(w_ms),
                    "cpu_ms": _summarize(c_ms),
                    "cpu_wall_ratio": _summarize(r_vals),
                    "supports_incremental": adapter.supports_incremental,
                    "scope": scope,
                }

            widget_1_row = _run_widget_case(mod_1_specs)
            widget_5_edits = _run_widget_case(edit_5_specs)

            wf_wall: list[float] = []
            wf_cpu: list[float] = []
            wf_ratios: list[float] = []
            wf_scope: dict[str, Any] = {}
            for _ in range(samples):
                widget_spy.reset()
                t0 = time.perf_counter()
                c0 = time.process_time()
                for fkey in ("needs_review", "confirmed_conflict", "all"):
                    adapter.apply_filter(fkey)
                    app.processEvents()
                wall = (time.perf_counter() - t0) * 1000.0
                cpu = (time.process_time() - c0) * 1000.0
                wf_wall.append(wall)
                wf_cpu.append(cpu)
                wf_ratios.append(_cpu_wall_ratio(cpu, wall))
                wf_scope = widget_spy.snapshot()

            widget_filter_switch = {
                "wall_ms": _summarize(wf_wall),
                "cpu_ms": _summarize(wf_cpu),
                "cpu_wall_ratio": _summarize(wf_ratios),
                "supports_incremental": adapter.supports_incremental,
                "scope": wf_scope,
            }
        finally:
            widget_spy.close()
            adapter.widget.close()
            adapter.widget.deleteLater()
            app.processEvents()

        by_size[str(seg_count)] = {
            "segments": seg_count,
            "finding_rows": row_count,
            "view_update_1_segment": view_1_seg,
            "view_update_5_segments": view_5_seg,
            "view_add_remove_5_segments": view_add_remove_5,
            "view_filter_switch": view_filter_switch,
            "widget_apply_1_row": widget_1_row,
            "widget_apply_5_edits": widget_5_edits,
            "widget_filter_switch": widget_filter_switch,
        }

    return {
        "samples": samples,
        "sizes": by_size,
    }


def measure_workload_memory_worker(
    *,
    repo_root: Path,
    segments: int,
    enable_tracemalloc: bool,
) -> dict[str, Any]:
    """Measure isolated OS RSS/PeakRSS (or tracemalloc) for loading a ``segments``-segment workbench."""
    src_dir = str((repo_root / "src").resolve())
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    tracemalloc_mod = None
    if enable_tracemalloc:
        import tracemalloc as _tm

        tracemalloc_mod = _tm
        tracemalloc_mod.start()

    with isolated_profile_env():
        from PySide6.QtWidgets import QApplication
        from wuwaterm_client import theme
        from wuwaterm_client.config import ClientConfig
        from wuwaterm_client.ui.main_window import MainWindow
        from wuwaterm_client.ui.manuscript_view import TRACK_TERMS

        app = QApplication.instance() or QApplication([])
        theme.apply_theme(app, theme.SCHEME_LIGHT)

        payload, basis = _build_populated_long_payload(segments, check_limits=False)
        t0 = time.perf_counter()
        c0 = time.process_time()
        window = MainWindow(config=ClientConfig())
        window.resize(1440, 900)
        window.show()
        view = window.manuscript_view
        view._controller.capabilities = frozenset()
        view._term_basis = basis
        view._set_payload(payload)
        view._records()
        view._show_track(TRACK_TERMS)
        view._show_segment_term_report()
        for target_key in ("all", "confirmed", "pending", "unhandled"):
            idx = view.term_filter_combo.findData(target_key)
            if idx >= 0:
                view.term_filter_combo.setCurrentIndex(idx)
                app.processEvents()
        wall_ms = (time.perf_counter() - t0) * 1000.0
        cpu_ms = (time.process_time() - c0) * 1000.0

        gc.collect()
        app.processEvents()
        rss_mib, peak_rss_mib = _memory_counters_mib()
        tm_cur_mib = tm_peak_mib = None
        if tracemalloc_mod is not None:
            cur_b, peak_b = tracemalloc_mod.get_traced_memory()
            tracemalloc_mod.stop()
            tm_cur_mib = round(cur_b / (1024.0 * 1024.0), 2)
            tm_peak_mib = round(peak_b / (1024.0 * 1024.0), 2)

        view._recovery_timer.stop()
        view._derived_timer.stop()
        view._caret_timer.stop()
        view.confirm_discard = lambda: True
        window.close()
        window.deleteLater()
        app.processEvents()

    return {
        "segments": segments,
        "wall_ms": round(wall_ms, 3),
        "cpu_ms": round(cpu_ms, 3),
        "cpu_wall_ratio": _cpu_wall_ratio(cpu_ms, wall_ms),
        "rss_mib": rss_mib,
        "peak_rss_mib": peak_rss_mib,
        "tracemalloc_current_mib": tm_cur_mib,
        "tracemalloc_peak_mib": tm_peak_mib,
    }


def _run_memory_subprocess(repo_root: Path, *, segments: int, enable_tracemalloc: bool) -> dict[str, Any]:
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_mem-worker-root",
        str(repo_root),
        "--segments",
        str(segments),
    ]
    if enable_tracemalloc:
        cmd.append("--tracemalloc")
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=240)
    if proc.returncode != 0:
        raise RuntimeError(
            f"memory worker failed ({proc.returncode}) for {repo_root} ({segments} seg):\n{proc.stderr}\n{proc.stdout}"
        )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def measure_workload_memory_by_size(
    repo_root: Path,
    samples: int,
    sizes: tuple[int, ...],
) -> dict[str, Any]:
    """Measure per-size isolated RSS/PeakRSS (without tracemalloc) and Python heap peak (with tracemalloc)."""
    by_size: dict[str, Any] = {}
    for seg_count in sizes:
        rss_vals: list[float | None] = []
        peak_rss_vals: list[float | None] = []
        wall_vals: list[float] = []
        cpu_vals: list[float] = []
        ratios: list[float] = []
        for _ in range(samples):
            res = _run_memory_subprocess(repo_root, segments=seg_count, enable_tracemalloc=False)
            rss_vals.append(res.get("rss_mib"))
            peak_rss_vals.append(res.get("peak_rss_mib"))
            wall_vals.append(float(res["wall_ms"]))
            cpu_vals.append(float(res["cpu_ms"]))
            ratios.append(float(res["cpu_wall_ratio"]))
        tm_res = _run_memory_subprocess(repo_root, segments=seg_count, enable_tracemalloc=True)
        by_size[str(seg_count)] = {
            "segments": seg_count,
            "rss_mib": _summarize_optional(rss_vals),
            "peak_rss_mib": _summarize_optional(peak_rss_vals),
            "tracemalloc_current_mib": _summarize([float(tm_res["tracemalloc_current_mib"])]),
            "tracemalloc_peak_mib": _summarize([float(tm_res["tracemalloc_peak_mib"])]),
            "wall_ms": _summarize(wall_vals),
            "cpu_ms": _summarize(cpu_vals),
            "cpu_wall_ratio": _summarize(ratios),
        }
    return {"samples": samples, "sizes": by_size}


def measure_inprocess_suite(
    *,
    repo_root: Path,
    samples: int,
    keystrokes: int,
    scroll_items: int,
    scroll_steps: int,
    sizes: tuple[int, ...],
) -> dict[str, Any]:
    """Run in-process benchmarks inside the current Python process against ``repo_root/src``."""
    src_dir = str((repo_root / "src").resolve())
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    with isolated_profile_env() as tmp_dir:
        from PySide6.QtWidgets import QApplication
        from wuwaterm_client import theme

        app = QApplication.instance() or QApplication([])
        theme.apply_theme(app, theme.SCHEME_LIGHT)

        populated_cache: dict[int, tuple[dict[str, Any], dict[str, Any]]] = {}
        t_suite0 = time.perf_counter()
        c_suite0 = time.process_time()

        typing_by_size = {
            str(seg_count): measure_typing_latency(app, keystrokes, segments=seg_count)
            for seg_count in sizes
        }
        default_typing_key = "500" if "500" in typing_by_size else str(sizes[0])

        list_refresh = measure_large_manuscript_refresh(app, samples, sizes=sizes, populated_cache=populated_cache)

        scroll_by_size = {
            str(seg_count): measure_scroll_perf(app, seg_count, samples, scroll_steps)
            for seg_count in sizes
        }
        scroll_default = (
            scroll_by_size[str(scroll_items)]
            if str(scroll_items) in scroll_by_size
            else measure_scroll_perf(app, scroll_items, samples, scroll_steps)
        )

        incremental = measure_incremental_updates(app, samples, sizes=sizes, populated_cache=populated_cache)
        draft_recovery = measure_draft_recovery(app, tmp_dir, samples)

        suite_wall_ms = (time.perf_counter() - t_suite0) * 1000.0
        suite_cpu_ms = (time.process_time() - c_suite0) * 1000.0

        return {
            "typing_latency": typing_by_size[default_typing_key],
            "typing_latency_by_size": typing_by_size,
            "large_manuscript_list_refresh": list_refresh,
            "scroll_perf": scroll_default,
            "scroll_perf_by_size": scroll_by_size,
            "incremental_update": incremental,
            "draft_recovery": draft_recovery,
            "process_cpu": {
                "wall_ms": round(suite_wall_ms, 3),
                "cpu_ms": round(suite_cpu_ms, 3),
                "cpu_wall_ratio": _cpu_wall_ratio(suite_cpu_ms, suite_wall_ms),
            },
        }


def run_revision_suite(
    repo_root: Path,
    *,
    label: str,
    quick: bool = False,
    samples: int = 3,
    cold_samples: int = 5,
    keystrokes: int = 30,
    scroll_items: int = 1000,
    scroll_steps: int = 25,
    sizes: tuple[int, ...] = _BENCH_SIZES,
) -> dict[str, Any]:
    """Measure all benchmark metrics for ``repo_root`` using isolated subprocesses."""
    repo_root = repo_root.resolve()
    run_samples = 1 if quick else max(1, samples)
    run_cold = 1 if quick else max(1, cold_samples)
    run_keys = 6 if quick else max(1, keystrokes)
    run_scroll_steps = 5 if quick else max(2, scroll_steps)
    run_sizes = tuple(sizes) or _BENCH_SIZES

    cold_and_idle = measure_cold_start_and_idle_rss(repo_root, run_cold)
    memory_by_size = measure_workload_memory_by_size(repo_root, run_samples, run_sizes)

    # Run in-process suite in a clean subprocess so `sys.modules` never leaks across revisions.
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_worker-root",
        str(repo_root),
        "--samples",
        str(run_samples),
        "--keystrokes",
        str(run_keys),
        "--items",
        str(scroll_items),
        "--scroll-steps",
        str(run_scroll_steps),
        "--sizes",
        ",".join(str(s) for s in run_sizes),
    ]
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(
            f"worker benchmark failed ({proc.returncode}) for {repo_root}:\n{proc.stderr}\n{proc.stdout}"
        )
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    inproc = json.loads(lines[-1])

    return {
        "label": label,
        "repo_root": str(repo_root),
        "platform": sys.platform,
        "qpa_platform": os.environ.get("QT_QPA_PLATFORM", "offscreen"),
        "mode": "quick" if quick else "standard",
        "cold_start": {
            "samples": cold_and_idle["samples"],
            "cold_start_ms": cold_and_idle["cold_start_ms"],
            "cold_start_cpu_ms": cold_and_idle["cold_start_cpu_ms"],
            "cold_start_cpu_wall_ratio": cold_and_idle["cold_start_cpu_wall_ratio"],
            "window_construct_ms": cold_and_idle["window_construct_ms"],
            "subprocess_wall_ms": cold_and_idle["subprocess_wall_ms"],
        },
        "idle_rss": {
            "samples": cold_and_idle["samples"],
            "rss_mib": cold_and_idle["idle_rss_mib"],
            "peak_rss_mib": cold_and_idle["idle_peak_rss_mib"],
            "tracemalloc_current_mib": cold_and_idle["idle_tracemalloc_current_mib"],
            "tracemalloc_peak_mib": cold_and_idle["idle_tracemalloc_peak_mib"],
        },
        "memory_by_size": memory_by_size,
        **inproc,
    }


def _export_git_ref(repo_root: Path, ref: str, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "archive", "--format=tar", ref],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"git archive {ref} failed ({proc.returncode}): {err}")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:*") as tf:
        tf.extractall(dest, filter="data")


def _resolve_git_sha(repo_root: Path, ref: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--short", ref],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _delta_pct(before: float | None, after: float | None) -> float | None:
    if before is None or after is None or before == 0:
        return None
    return round(((after - before) / before) * 100.0, 2)


def build_comparison(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compute side-by-side summary rows for all 6 benchmark metrics."""
    b_rss = (before["idle_rss"]["rss_mib"] or {}).get("p50")
    a_rss = (after["idle_rss"]["rss_mib"] or {}).get("p50")

    rows = [
        {
            "metric": "cold_start_ms (import + MainWindow)",
            "before": before["cold_start"]["cold_start_ms"]["p50"],
            "after": after["cold_start"]["cold_start_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "window_construct_ms (MainWindow only)",
            "before": before["cold_start"]["window_construct_ms"]["p50"],
            "after": after["cold_start"]["window_construct_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "idle_rss_mib",
            "before": b_rss,
            "after": a_rss,
            "unit": "MiB",
        },
        {
            "metric": "typing_keystroke_p50_ms (500 seg)",
            "before": before["typing_latency"]["keystroke_dispatch_ms"]["p50"],
            "after": after["typing_latency"]["keystroke_dispatch_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "typing_keystroke_p95_ms (500 seg)",
            "before": before["typing_latency"]["keystroke_dispatch_ms"]["p95"],
            "after": after["typing_latency"]["keystroke_dispatch_ms"]["p95"],
            "unit": "ms",
        },
        {
            "metric": "typing_state_sync_p50_ms (500 seg)",
            "before": before["typing_latency"]["state_sync_ms"]["p50"],
            "after": after["typing_latency"]["state_sync_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "typing_state_sync_p95_ms (500 seg)",
            "before": before["typing_latency"]["state_sync_ms"]["p95"],
            "after": after["typing_latency"]["state_sync_ms"]["p95"],
            "unit": "ms",
        },
    ]

    b_sizes = before["large_manuscript_list_refresh"]["sizes"]
    a_sizes = after["large_manuscript_list_refresh"]["sizes"]
    common_sizes = sorted((key for key in b_sizes if key in a_sizes), key=int)
    for size_key in common_sizes:
        b_sz = b_sizes[size_key]
        a_sz = a_sizes[size_key]
        rows.extend([
            {
                "metric": f"manuscript_{size_key}_segment_load_ms",
                "before": b_sz["segment_list_load_ms"]["p50"],
                "after": a_sz["segment_list_load_ms"]["p50"],
                "unit": "ms",
            },
            {
                "metric": f"manuscript_{size_key}_term_load_ms",
                "before": b_sz["term_report_load_ms"]["p50"],
                "after": a_sz["term_report_load_ms"]["p50"],
                "unit": "ms",
            },
            {
                "metric": f"manuscript_{size_key}_filter_cycle_ms",
                "before": b_sz["view_filter_cycle_ms"]["p50"],
                "after": a_sz["view_filter_cycle_ms"]["p50"],
                "unit": "ms",
            },
            {
                "metric": f"widget_{size_key}_bulk_load_ms",
                "before": b_sz["widget_bulk_load_ms"]["p50"],
                "after": a_sz["widget_bulk_load_ms"]["p50"],
                "unit": "ms",
            },
            {
                "metric": f"widget_{size_key}_filter_cycle_ms",
                "before": b_sz["widget_filter_cycle_ms"]["p50"],
                "after": a_sz["widget_filter_cycle_ms"]["p50"],
                "unit": "ms",
            },
        ])

    rows.extend([
        {
            "metric": "scroll_viewport_render_1000_ms",
            "before": before["scroll_perf"]["viewport_scroll_render_ms"]["p50"],
            "after": after["scroll_perf"]["viewport_scroll_render_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "scroll_5_jumps_1000_ms",
            "before": before["scroll_perf"]["scroll_5_jumps_ms"]["p50"],
            "after": after["scroll_perf"]["scroll_5_jumps_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "scroll_resize_relayout_1000_ms",
            "before": before["scroll_perf"]["resize_relayout_render_ms"]["p50"],
            "after": after["scroll_perf"]["resize_relayout_render_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "draft_recovery_deserialize_500_ms",
            "before": before["draft_recovery"]["deserialize_ms"]["p50"],
            "after": after["draft_recovery"]["deserialize_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "draft_recovery_restore_500_ms",
            "before": before["draft_recovery"]["restore_workbench_ms"]["p50"],
            "after": after["draft_recovery"]["restore_workbench_ms"]["p50"],
            "unit": "ms",
        },
        {
            "metric": "draft_recovery_total_500_ms",
            "before": before["draft_recovery"]["total_ms"]["p50"],
            "after": after["draft_recovery"]["total_ms"]["p50"],
            "unit": "ms",
        },
    ])

    b_typing_sz = before.get("typing_latency_by_size") or {}
    a_typing_sz = after.get("typing_latency_by_size") or {}
    for size_key in sorted((k for k in b_typing_sz if k in a_typing_sz), key=int):
        b_t = b_typing_sz[size_key]
        a_t = a_typing_sz[size_key]
        rows.extend([
            {
                "metric": f"typing_{size_key}_keystroke_p50_ms",
                "before": b_t["keystroke_dispatch_ms"]["p50"],
                "after": a_t["keystroke_dispatch_ms"]["p50"],
                "unit": "ms",
            },
            {
                "metric": f"typing_{size_key}_keystroke_p95_ms",
                "before": b_t["keystroke_dispatch_ms"]["p95"],
                "after": a_t["keystroke_dispatch_ms"]["p95"],
                "unit": "ms",
            },
            {
                "metric": f"typing_{size_key}_state_sync_p50_ms",
                "before": b_t["state_sync_ms"]["p50"],
                "after": a_t["state_sync_ms"]["p50"],
                "unit": "ms",
            },
            {
                "metric": f"typing_{size_key}_state_sync_p95_ms",
                "before": b_t["state_sync_ms"]["p95"],
                "after": a_t["state_sync_ms"]["p95"],
                "unit": "ms",
            },
        ])

    b_scroll_sz = before.get("scroll_perf_by_size") or {}
    a_scroll_sz = after.get("scroll_perf_by_size") or {}
    for size_key in sorted((k for k in b_scroll_sz if k in a_scroll_sz), key=int):
        b_sc = b_scroll_sz[size_key]
        a_sc = a_scroll_sz[size_key]
        rows.extend([
            {
                "metric": f"scroll_{size_key}_viewport_render_ms",
                "before": b_sc["viewport_scroll_render_ms"]["p50"],
                "after": a_sc["viewport_scroll_render_ms"]["p50"],
                "unit": "ms",
            },
            {
                "metric": f"scroll_{size_key}_5_jumps_ms",
                "before": b_sc["scroll_5_jumps_ms"]["p50"],
                "after": a_sc["scroll_5_jumps_ms"]["p50"],
                "unit": "ms",
            },
            {
                "metric": f"scroll_{size_key}_resize_relayout_ms",
                "before": b_sc["resize_relayout_render_ms"]["p50"],
                "after": a_sc["resize_relayout_render_ms"]["p50"],
                "unit": "ms",
            },
        ])

    b_inc_sz = (before.get("incremental_update") or {}).get("sizes") or {}
    a_inc_sz = (after.get("incremental_update") or {}).get("sizes") or {}
    for size_key in sorted((k for k in b_inc_sz if k in a_inc_sz), key=int):
        b_inc = b_inc_sz[size_key]
        a_inc = a_inc_sz[size_key]
        for case_key, label_key in (
            ("view_update_1_segment", "view_update_1_seg_ms"),
            ("view_update_5_segments", "view_update_5_seg_ms"),
            ("view_add_remove_5_segments", "view_add_remove_5_seg_ms"),
            ("view_filter_switch", "view_filter_switch_ms"),
            ("widget_apply_1_row", "widget_apply_1_row_ms"),
            ("widget_apply_5_edits", "widget_apply_5_edits_ms"),
            ("widget_filter_switch", "widget_filter_switch_ms"),
        ):
            if case_key in b_inc and case_key in a_inc:
                rows.append({
                    "metric": f"inc_{size_key}_{label_key}",
                    "before": b_inc[case_key]["wall_ms"]["p50"],
                    "after": a_inc[case_key]["wall_ms"]["p50"],
                    "unit": "ms",
                })

    b_mem_sz = (before.get("memory_by_size") or {}).get("sizes") or {}
    a_mem_sz = (after.get("memory_by_size") or {}).get("sizes") or {}
    for size_key in sorted((k for k in b_mem_sz if k in a_mem_sz), key=int):
        b_m = b_mem_sz[size_key]
        a_m = a_mem_sz[size_key]
        rows.extend([
            {
                "metric": f"memory_{size_key}_rss_mib",
                "before": (b_m.get("rss_mib") or {}).get("p50"),
                "after": (a_m.get("rss_mib") or {}).get("p50"),
                "unit": "MiB",
            },
            {
                "metric": f"memory_{size_key}_peak_rss_mib",
                "before": (b_m.get("peak_rss_mib") or {}).get("p50"),
                "after": (a_m.get("peak_rss_mib") or {}).get("p50"),
                "unit": "MiB",
            },
            {
                "metric": f"memory_{size_key}_tracemalloc_peak_mib",
                "before": (b_m.get("tracemalloc_peak_mib") or {}).get("p50"),
                "after": (a_m.get("tracemalloc_peak_mib") or {}).get("p50"),
                "unit": "MiB",
            },
        ])

    for row in rows:
        row["delta_pct"] = _delta_pct(row["before"], row["after"])

    return {
        "before_label": before["label"],
        "after_label": after["label"],
        "before": before,
        "after": after,
        "summary": rows,
    }


def format_comparison_text(comparison: dict[str, Any]) -> str:
    lines = [
        f"=== Before/After Workbench Benchmark ({comparison['before_label']} -> {comparison['after_label']}) ===",
        f"{'Metric':<42} | {'Before':>10} | {'After':>10} | {'Delta':>9}",
        "-" * 80,
    ]
    for row in comparison["summary"]:
        b_val = f"{row['before']:.2f} {row['unit']}" if row["before"] is not None else "N/A"
        a_val = f"{row['after']:.2f} {row['unit']}" if row["after"] is not None else "N/A"
        d_val = f"{row['delta_pct']:+.1f}%" if row["delta_pct"] is not None else "N/A"
        lines.append(f"{row['metric']:<42} | {b_val:>10} | {a_val:>10} | {d_val:>9}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare WuwaTerm Windows workbench performance across revisions")
    parser.add_argument("--_worker-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_mem-worker-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--segments", type=int, default=500, help=argparse.SUPPRESS)
    parser.add_argument("--tracemalloc", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--repo-root", type=Path, help="Measure a single checkout directory instead of comparing two")
    parser.add_argument("--before-root", type=Path, help="Existing checkout directory for the 'before' revision")
    parser.add_argument("--after-root", type=Path, help="Existing checkout directory for the 'after' revision")
    parser.add_argument("--before-ref", default="e6835f3", help="Git ref to export for 'before' when --before-root omitted")
    parser.add_argument(
        "--after-ref",
        default="WORKTREE",
        help="Git ref to export for 'after' when --after-root omitted (default: WORKTREE measures live checkout)",
    )
    parser.add_argument("--quick", action="store_true", help="Fast single-sample smoke run")
    parser.add_argument("--samples", type=int, default=3, help="Sample count for list/scroll/recovery benchmarks")
    parser.add_argument("--cold-samples", type=int, default=5, help="Sample count for cold start / idle RSS subprocesses")
    parser.add_argument("--keystrokes", type=int, default=30, help="Keystroke count for typing latency")
    parser.add_argument("--items", type=int, default=1000, help="Row count for scroll benchmark (default: 1000)")
    parser.add_argument("--scroll-steps", type=int, default=25, help="Viewport scroll steps (default: 25)")
    parser.add_argument("--sizes", default="200,500,1000", help="Comma-separated segment counts for list refresh")
    parser.add_argument("--json", action="store_true", help="Emit JSON only")
    args = parser.parse_args(argv)

    if args._mem_worker_root is not None:
        mem_payload = measure_workload_memory_worker(
            repo_root=args._mem_worker_root,
            segments=args.segments,
            enable_tracemalloc=args.tracemalloc,
        )
        print(json.dumps(mem_payload, ensure_ascii=False))
        return 0

    sizes = tuple(int(part) for part in args.sizes.split(",") if part.strip())
    if not sizes or any(s <= 0 for s in sizes):
        parser.error("--sizes must contain positive integers")

    if args._worker_root is not None:
        payload = measure_inprocess_suite(
            repo_root=args._worker_root,
            samples=args.samples,
            keystrokes=args.keystrokes,
            scroll_items=args.items,
            scroll_steps=args.scroll_steps,
            sizes=sizes,
        )
        print(json.dumps(payload, ensure_ascii=False))
        return 0

    if args.repo_root is not None:
        single = run_revision_suite(
            args.repo_root,
            label=str(args.repo_root),
            quick=args.quick,
            samples=args.samples,
            cold_samples=args.cold_samples,
            keystrokes=args.keystrokes,
            scroll_items=args.items,
            scroll_steps=args.scroll_steps,
            sizes=sizes,
        )
        print(json.dumps(single, ensure_ascii=False, indent=2))
        return 0

    work_repo = Path(__file__).resolve().parents[1]

    if args.before_root is not None:
        before_res = run_revision_suite(
            args.before_root,
            label=args.before_ref,
            quick=args.quick,
            samples=args.samples,
            cold_samples=args.cold_samples,
            keystrokes=args.keystrokes,
            scroll_items=args.items,
            scroll_steps=args.scroll_steps,
            sizes=sizes,
        )
    else:
        before_label = _resolve_git_sha(work_repo, args.before_ref)
        with tempfile.TemporaryDirectory(prefix="win-bench-before-") as tmp_before:
            before_dir = Path(tmp_before)
            _export_git_ref(work_repo, args.before_ref, before_dir)
            before_res = run_revision_suite(
                before_dir,
                label=before_label,
                quick=args.quick,
                samples=args.samples,
                cold_samples=args.cold_samples,
                keystrokes=args.keystrokes,
                scroll_items=args.items,
                scroll_steps=args.scroll_steps,
                sizes=sizes,
            )

    if args.after_root is not None:
        after_res = run_revision_suite(
            args.after_root,
            label=str(args.after_root),
            quick=args.quick,
            samples=args.samples,
            cold_samples=args.cold_samples,
            keystrokes=args.keystrokes,
            scroll_items=args.items,
            scroll_steps=args.scroll_steps,
            sizes=sizes,
        )
    elif args.after_ref == "WORKTREE":
        after_res = run_revision_suite(
            work_repo,
            label=_resolve_git_sha(work_repo, "HEAD"),
            quick=args.quick,
            samples=args.samples,
            cold_samples=args.cold_samples,
            keystrokes=args.keystrokes,
            scroll_items=args.items,
            scroll_steps=args.scroll_steps,
            sizes=sizes,
        )
    else:
        after_label = _resolve_git_sha(work_repo, args.after_ref)
        with tempfile.TemporaryDirectory(prefix="win-bench-after-") as tmp_after:
            after_dir = Path(tmp_after)
            _export_git_ref(work_repo, args.after_ref, after_dir)
            after_res = run_revision_suite(
                after_dir,
                label=after_label,
                quick=args.quick,
                samples=args.samples,
                cold_samples=args.cold_samples,
                keystrokes=args.keystrokes,
                scroll_items=args.items,
                scroll_steps=args.scroll_steps,
                sizes=sizes,
            )
    comparison = build_comparison(before_res, after_res)
    if args.json:
        print(json.dumps(comparison, ensure_ascii=False, indent=2))
    else:
        print(format_comparison_text(comparison))
        print(json.dumps(comparison, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
