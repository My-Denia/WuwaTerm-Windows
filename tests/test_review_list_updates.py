"""What a review list must do when its underlying state changes.

Two kinds of change matter here and neither is visible to the Qt model on its own:
a row payload that carries a position, and a per-row status that a cache answers
from state the cache has to notice was edited in place.
"""
from __future__ import annotations

import contextlib
from typing import Any

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QSize  # noqa: E402
from PySide6.QtWidgets import QApplication, QListView  # noqa: E402

from wuwaterm_client import manuscript, segment_records as sr  # noqa: E402
from wuwaterm_client.segmentation import pair_segments  # noqa: E402
from wuwaterm_client.ui import review_models, review_states  # noqa: E402
from wuwaterm_client.ui.review_models import (  # noqa: E402
    _SIZE_CACHE_EVICT,
    ReviewRow,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_delegate_size_cache_holds_a_2000_segment_document_and_evicts_incrementally(
    qapp,
) -> None:
    """2000 segments produce 4002 rows; the cache must hold them without a wipe.

    A full clear re-measured every row on the next layout, which is the stall the
    old 4096-entry ceiling produced just past that size.
    """
    view = QListView()
    delegate = review_models.CachedRowDelegate(view)
    view.resize(320, 480)
    view.show()
    qapp.processEvents()
    try:
        assert review_models._MAX_SIZE_CACHE >= 8192
        model = review_models.ReviewListModel(view)
        model.set_rows([ReviewRow(text=f"row {i}", state=review_states.VERIFIED) for i in range(4002)])
        view.setModel(model)
        metrics = view.fontMetrics()
        font_key = (view.font().family(), float(view.font().pointSizeF()))

        # Measure a distinct text per row: 4002 entries, none evicted.
        for i in range(4002):
            delegate._measure(view, metrics, font_key, f"row {i}", False)
        assert len(delegate._size_cache) == 4002

        # Past the ceiling only the oldest entries go, and the newest survive.
        overflow = review_models._MAX_SIZE_CACHE + _SIZE_CACHE_EVICT
        for i in range(4002, overflow):
            delegate._measure(view, metrics, font_key, f"row {i}", False)
        assert 0 < len(delegate._size_cache) <= review_models._MAX_SIZE_CACHE
        newest_key = (view.viewport().width(), font_key[0], font_key[1], False, f"row {overflow - 1}")
        assert delegate._size_cache.get(newest_key) is not None
        assert isinstance(delegate._size_cache[newest_key], QSize)

        # A cached row is not measured again: the answer is the same object.
        cached = delegate._measure(view, metrics, font_key, f"row {overflow - 1}", False)
        assert cached is delegate._size_cache[newest_key]

        # A width change still invalidates everything: widths decide the height.
        assert len(delegate._size_cache) > 0
        view.resize(360, 480)
        qapp.processEvents()
        delegate._measure(view, metrics, font_key, "row 0", False)
        assert delegate._last_width == view.viewport().width()
    finally:
        view.close()


def test_delegate_size_cache_key_covers_state_icon_and_text(qapp) -> None:
    """A row that gains an icon or changes text must not reuse the old height."""
    view = QListView()
    delegate = review_models.CachedRowDelegate(view)
    view.resize(320, 480)
    view.show()
    qapp.processEvents()
    try:
        metrics = view.fontMetrics()
        font_key = (view.font().family(), float(view.font().pointSizeF()))
        plain = delegate._measure(view, metrics, font_key, "共鸣者\nRover", False)
        with_icon = delegate._measure(view, metrics, font_key, "共鸣者\nRover", True)
        assert plain is not with_icon
        longer = delegate._measure(view, metrics, font_key, "共鸣者\nRover · second line", False)
        assert longer.height() >= plain.height()
        assert delegate._size_cache[
            (view.viewport().width(), font_key[0], font_key[1], False, "共鸣者\nRover")
        ] is plain
    finally:
        view.close()


SEGMENTS = 60


class _ModelSignalSpy:
    """Count Qt model mutation signals on a ModelListView's source model."""

    def __init__(self, widget: Any) -> None:
        self._model = widget.source_model
        self._connections: list[tuple[Any, Any]] = []
        self._counts: dict[str, int] = {}
        self.reset()
        for sig, slot in (
            (self._model.modelReset, self._on_reset),
            (self._model.rowsInserted, self._on_inserted),
            (self._model.rowsRemoved, self._on_removed),
            (self._model.dataChanged, self._on_data_changed),
        ):
            sig.connect(slot)
            self._connections.append((sig, slot))

    def _on_reset(self) -> None:
        self._counts["model_reset_count"] += 1

    def _on_inserted(self, _parent: Any, first: int, last: int) -> None:
        self._counts["rows_inserted_rows"] += max(0, last - first + 1)

    def _on_removed(self, _parent: Any, first: int, last: int) -> None:
        self._counts["rows_removed_rows"] += max(0, last - first + 1)

    def _on_data_changed(self, top_left: Any, bottom_right: Any, *_args: Any) -> None:
        if top_left.isValid() and bottom_right.isValid():
            self._counts["data_changed_rows"] += max(0, bottom_right.row() - top_left.row() + 1)

    def reset(self) -> None:
        self._counts = {
            "model_reset_count": 0,
            "rows_inserted_rows": 0,
            "rows_removed_rows": 0,
            "data_changed_rows": 0,
        }

    def snapshot(self) -> dict[str, Any]:
        c = dict(self._counts)
        total_rows = int(self._model.rowCount())
        touched = (
            total_rows
            if c["model_reset_count"] > 0
            else c["rows_inserted_rows"] + c["rows_removed_rows"] + c["data_changed_rows"]
        )
        return {
            **c,
            "total_rows": total_rows,
            "touched_rows": touched,
            "touched_ratio": round(touched / total_rows, 6) if total_rows > 0 else 0.0,
        }

    def close(self) -> None:
        for sig, slot in self._connections:
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect(slot)
        self._connections.clear()


def _finding(
    req: Any, zh: str, en: str, *, verdict: str, candidate_id: str, category: str
) -> dict[str, Any]:
    s_pos = req.source.index(zh)
    t_pos = req.target.index(en)
    return {
        "rule_id": sr.TERM_PAIR_RULE,
        "source_span": {"start": s_pos, "end": s_pos + len(zh), "text": zh},
        "target_span": {"start": t_pos, "end": t_pos + len(en), "text": en},
        "verdict": verdict,
        "candidates": [{"candidate_id": candidate_id, "zh": zh, "en": en, "category": category}],
        "candidates_truncated": False,
    }


def _apply_segment_report(
    payload: dict[str, Any], idx: int, basis: dict[str, Any], findings: list[dict[str, Any]]
) -> dict[str, Any]:
    req = sr.plan_request(payload, idx, basis)
    report = {
        "request_id": f"test-seg-{idx}",
        "rule_version": basis["rule_version"],
        "dictionary": basis["dictionary"],
        "matcher_revision": basis["matcher_revision"],
        "coverage": {"evaluated": len(findings), "not_evaluated": 0, "rules": list(sr.COVERAGE_RULES)},
        "truncated": False,
        "findings": findings,
    }
    applied = sr.apply_response(payload, req, report, basis)
    assert applied.outcome == "stored", f"segment {idx}: {applied.outcome}"
    return sr.with_parts(payload, applied.parts)


def _build_populated_payload(segments: int = SEGMENTS) -> tuple[dict[str, Any], dict[str, Any]]:
    src_pad = "声骸共振记录校验。" * 50
    tgt_pad = " Echo resonance log check." * 38
    source = "\n\n".join(
        f"第{i + 1:04d}段：共鸣者漂泊者在今州城核对声骸共鸣频率与数值 {i + 10}。{src_pad}"
        for i in range(segments)
    )
    target = "\n\n".join(
        f"Segment {i + 1:04d}: Rover verifies the Echo resonance frequency value {i + 10} in Jinzhou.{tgt_pad}"
        for i in range(segments)
    )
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
    payload = sr.with_parts(payload, sr.rebuild(payload, pairs, basis, check_limits=False))
    for idx in range(len(pairs)):
        req = sr.plan_request(payload, idx, basis)
        echo_verdict = "confirmed_conflict" if idx % 2 == 0 else "needs_review"
        findings = [
            _finding(req, "共鸣者", "Rover", verdict="verified_constraint", candidate_id=f"{1:064x}", category="character"),
            _finding(req, "声骸", "Echo", verdict=echo_verdict, candidate_id=f"{2:064x}", category="system"),
        ]
        payload = _apply_segment_report(payload, idx, basis, findings)
    payload["progress"] = {"current": len(pairs) // 2, "completed": list(range(0, len(pairs), 2))}
    return payload, basis


def _build_mutated_parts(
    base_payload: dict[str, Any],
    basis: dict[str, Any],
    *,
    add_indices: tuple[int, ...],
    remove_echo_indices: tuple[int, ...],
):
    payload = dict(base_payload)
    target_indices = sorted(set(add_indices) | set(remove_echo_indices))
    segments_copy = [dict(seg) for seg in payload.get("segments") or ()]
    for idx in target_indices:
        segments_copy[idx]["status"] = "stale"
    payload["segments"] = segments_copy
    for idx in target_indices:
        req = sr.plan_request(payload, idx, basis)
        findings = [
            _finding(req, "共鸣者", "Rover", verdict="verified_constraint", candidate_id=f"{1:064x}", category="character"),
        ]
        if idx not in remove_echo_indices:
            echo_verdict = "confirmed_conflict" if idx % 2 == 0 else "needs_review"
            findings.append(
                _finding(req, "声骸", "Echo", verdict=echo_verdict, candidate_id=f"{2:064x}", category="system")
            )
        if idx in add_indices:
            findings.append(
                _finding(req, "今州城", "Jinzhou", verdict="needs_review", candidate_id=f"{3:064x}", category="place")
            )
        payload = _apply_segment_report(payload, idx, basis, findings)
    return sr.parts_of(payload)


def test_add_remove_findings_touches_only_the_rows_it_changed(qapp) -> None:
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    payload, basis = _build_populated_payload(SEGMENTS)
    base_parts = sr.parts_of(payload)
    five = (0, SEGMENTS // 4, SEGMENTS // 2, (SEGMENTS * 3) // 4, SEGMENTS - 1)
    parts = _build_mutated_parts(
        payload, basis, add_indices=five[:3], remove_echo_indices=five[3:]
    )

    view = ManuscriptView(ApiClient(None))
    view.resize(1280, 760)
    view.show()
    qapp.processEvents()
    findings_spy = _ModelSignalSpy(view.terms_page.findings)
    try:
        view._controller.reviews.capabilities = frozenset()
        view._term_basis = basis
        view._replace_document(payload)
        view._controller.edits.records(view._term_basis)
        view._show_track(0)
        index = view.terms_page.term_filter_combo.findData("all")
        if index >= 0:
            view.terms_page.term_filter_combo.setCurrentIndex(index)
        view._show_segment_term_report()
        qapp.processEvents()

        findings_spy.reset()
        view._controller.edits.put_parts(parts)
        view._show_segment_term_report()
        qapp.processEvents()

        findings = findings_spy.snapshot()

        # No whole-table reset, and the changed rows stay a small minority.
        assert findings["model_reset_count"] == 0
        assert findings["touched_ratio"] < 0.10, findings
        # The five segments are really there: three gained a finding, two lost one.
        assert findings["rows_inserted_rows"] == 3
        assert findings["rows_removed_rows"] == 2

        # The same edit coming back is a no-op for the models.
        findings_spy.reset()
        view._controller.edits.put_parts(base_parts)
        view._show_segment_term_report()
        qapp.processEvents()
        restored = findings_spy.snapshot()
        assert restored["model_reset_count"] == 0
        assert restored["touched_ratio"] < 0.10, restored

        # Selecting a finding still resolves to its business finding, by id.
        view.select_finding_index(0)
        qapp.processEvents()
        assert view.current_finding_index() == 0
        assert view.terms_page.findings.source_model.row_at(view.terms_page.findings.current_source_row()) is not None
    finally:
        findings_spy.close()
        view._derived_timer.stop()
        view._caret_timer.stop()
        view._recovery_timer.stop()
        view.confirm_discard = lambda: True
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_segment_status_tracks_in_place_failures_without_a_second_cache(qapp) -> None:
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    payload, _basis = _build_populated_payload(SEGMENTS)
    view = ManuscriptView(ApiClient(None))
    view.resize(1280, 760)
    view.show()
    qapp.processEvents()
    try:
        view._controller.reviews.capabilities = frozenset()
        # Before the session's first check: records read as saved, so it is a
        # recorded failure that decides this pair's status.
        view._term_basis = None
        view._replace_document(payload)
        pairs = view._controller.edits.current_pairs()
        key = pairs[0].index

        assert view._segment_status(pairs[0]) == "saved"
        view._session.failures[key] = "failed"
        assert view._segment_status(pairs[0]) == "failed"

        view._session.failures.pop(key, None)
        assert view._segment_status(pairs[0]) == "saved"
    finally:
        view._derived_timer.stop()
        view._caret_timer.stop()
        view._recovery_timer.stop()
        view.confirm_discard = lambda: True
        view.close()
        view.deleteLater()
        qapp.processEvents()


def test_hidden_term_review_waits_for_the_track_or_navigation(qapp, monkeypatch):
    """On 3,200 units, 30 offscreen refreshes averaged 34.22 ms before and 2.62 ms after.

    Count full projections on a smaller manuscript so the check is independent of CPU speed.
    """
    from wuwaterm_client import strings
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import (
        TRACK_SEGMENTS,
        TRACK_TERMS,
        ManuscriptView,
    )

    payload, basis = _build_populated_payload(12)
    view = ManuscriptView(ApiClient(None))
    view._replace_document(payload)
    view._controller.reviews.capabilities = frozenset()
    view._term_basis = basis
    view.set_inspector_visible(False)
    calls = []
    review = sr.term_review

    def counted(*args, **kwargs):
        calls.append(1)
        return review(*args, **kwargs)

    monkeypatch.setattr(sr, "term_review", counted)
    try:
        for _ in range(2):
            view.target_edit.textCursor().insertText("x")
            view._refresh_derived()
        view._open_inspector(view.reference_scroll)
        references = view._collect_official_terms()
        assert any(term.source == "声骸" for term in references.terms)
        assert not calls
        view._show_track(TRACK_SEGMENTS)
        expected = 2 * (len(payload["segments"]) - 1)
        button = view.terms_track_button
        assert button.text() == button.accessibleName() == strings.MANUSCRIPT_TRACK_TERMS.format(count=expected)
        view.target_edit.textCursor().insertText("y")
        view._refresh_derived()
        label = view.report_label.text()
        assert label and not calls
        view._show_track(TRACK_TERMS)
        assert len(calls) == 1 and len(view._terms.places) == expected
        assert view.report_label.text() == label
        assert view._collect_official_terms() == references
        assert view.terms_page.findings.source_model.rowCount() == expected

        view.set_inspector_visible(False)
        view.target_edit.textCursor().insertText("z")
        view._refresh_derived()
        assert len(calls) == 1 and "Echo" in view.report_markdown()
        view._step_term_problem(1)
        assert len(calls) == 2 and view.current_finding_index() in view._terms.problems
        assert view.terms_page.isVisibleTo(view)

        view._show_track(TRACK_SEGMENTS)
        view.target_edit.textCursor().insertText("z")
        view._refresh_derived()
        monkeypatch.setattr(view, "confirm_discard", lambda: True)
        assert view.new_document()
        view._show_track(TRACK_TERMS)
        assert button.text() == button.accessibleName() == strings.MANUSCRIPT_TRACK_TERMS.format(count=0)
        assert view._terms is None and len(calls) == 2
    finally:
        view.close()
