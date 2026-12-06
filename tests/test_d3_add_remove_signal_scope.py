"""D3 regression: adding and removing findings touches only the rows it changed.

Measured with the same signal spy the benchmark uses, because the point is the
scope of the Qt notifications, not the wall clock. Before this change the finding
rows carried their index in ``user_data``, so one add/remove ahead of a row made
every row after it a different row: ~100% of the list came back as ``dataChanged``.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import compare_perf_revisions as bench  # noqa: E402

SEGMENTS = 60


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_add_remove_findings_touches_only_the_rows_it_changed(qapp) -> None:
    from wuwaterm_client import segment_records as sr
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    with bench.isolated_profile_env():
        payload, basis = bench._build_populated_long_payload(SEGMENTS, check_limits=False)
        base_parts = sr.parts_of(payload)
        five = tuple(bench._distinct_sample_indices(SEGMENTS, 5))
        parts = bench._build_mutated_parts(
            payload, basis, add_indices=five[:3], remove_echo_indices=five[3:]
        )

        view = ManuscriptView(ApiClient(None))
        view.resize(1280, 760)
        view.show()
        qapp.processEvents()
        findings_spy = bench._ModelSignalSpy(view.findings)
        groups_spy = bench._ModelSignalSpy(view.term_groups)
        try:
            view._controller.capabilities = frozenset()
            view._term_basis = basis
            view._set_payload(payload)
            view._records()
            view._show_track(0)
            index = view.term_filter_combo.findData("all")
            if index >= 0:
                view.term_filter_combo.setCurrentIndex(index)
            view._show_segment_term_report()
            qapp.processEvents()

            findings_spy.reset()
            groups_spy.reset()
            view._put_parts(parts)
            view._show_segment_term_report()
            qapp.processEvents()

            findings = findings_spy.snapshot()["source"]
            groups = groups_spy.snapshot()["source"]

            # No whole-table reset, and the changed rows stay a small minority.
            assert findings["model_reset_count"] == 0
            assert groups["model_reset_count"] == 0
            assert findings["touched_ratio"] < 0.10, findings
            assert groups["touched_ratio"] < 0.10, groups
            # The five segments are really there: three gained a finding, two lost one.
            assert findings["rows_inserted_rows"] == 3
            assert findings["rows_removed_rows"] == 2

            # The same edit coming back is a no-op for the models.
            findings_spy.reset()
            groups_spy.reset()
            view._put_parts(base_parts)
            view._show_segment_term_report()
            qapp.processEvents()
            restored = findings_spy.snapshot()["source"]
            assert restored["model_reset_count"] == 0
            assert restored["touched_ratio"] < 0.10, restored

            # Selecting a finding still resolves to its business finding, by id.
            view.select_finding_index(0)
            qapp.processEvents()
            assert view.current_finding_index() == 0
            assert view.findings.source_model.row_at(view.findings.current_source_row()) is not None
        finally:
            findings_spy.close()
            groups_spy.close()
            view._derived_timer.stop()
            view._caret_timer.stop()
            view._recovery_timer.stop()
            view.confirm_discard = lambda: True
            view.close()
            view.deleteLater()
            qapp.processEvents()
